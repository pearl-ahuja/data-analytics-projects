import json, re, sqlite3, tempfile, time
from pathlib import Path

import pandas as pd
import streamlit as st
from google import genai

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent  # the Olist project folder
DB = Path(tempfile.gettempdir()) / "olist_bot.db"


def table_name(path):
    name = path.stem.lower()
    name = re.sub(r"^olist_|_dataset|_?clean(ed)?_?", "", name)
    return re.sub(r"\W+", "_", name).strip("_")


def find_files():
    """One file per table. Cleaned data wins over raw data."""
    files = [p for p in (PROJECT / "data_cleaned").rglob("*")
             if p.suffix.lower() in (".csv", ".xlsx") and "geolocation" not in p.name.lower()]
    files.sort(key=lambda p: ("clean" not in str(p.relative_to(PROJECT)).lower(), str(p)))
    chosen = {}
    for p in files:
        chosen.setdefault(table_name(p), p)
    return chosen


@st.cache_resource(show_spinner="Loading the Olist data...")
def build_database():
    files = find_files()
    if not files:
        st.error("No CSV or Excel files found in the project folder.")
        st.stop()
    DB.unlink(missing_ok=True)
    con = sqlite3.connect(DB)
    schema = []
    for name, path in files.items():
        df = pd.read_csv(path) if path.suffix.lower() == ".csv" else pd.read_excel(path)
        for col in df.columns:
            values = df[col].dropna().astype(str)
            if len(values) and values.head(20).str.match(r"\d{2}-\d{2}-\d{4}").all():
                dates = pd.to_datetime(df[col], format="mixed", dayfirst=True, errors="coerce")
                df[col] = dates.dt.strftime("%Y-%m-%d %H:%M:%S")
        df.to_sql(name, con, index=False, if_exists="replace")
        sample = df.head(2).astype(str).to_dict("records")
        schema.append(f"Table {name} ({len(df)} rows)\nColumns: {list(df.columns)}\nSample: {sample}")
    con.close()
    return "\n\n".join(schema)


def project_notes():
    docs = [HERE / "project_notes.md", *sorted(PROJECT.rglob("README*.md"))]
    text = "\n\n".join(p.read_text(errors="ignore") for p in docs
                       if p.exists() and p != HERE / "README.md")
    return text[:15000]


def run_sql(sql):
    """Read-only, single statement, max 100 rows, 20 second limit."""
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, 33}  # 33 = recursive CTE
    con.set_authorizer(lambda action, *_: sqlite3.SQLITE_OK if action in allowed else sqlite3.SQLITE_DENY)
    start = time.time()
    con.set_progress_handler(lambda: time.time() - start > 20, 10000)
    try:
        cur = con.execute(sql)
        return pd.DataFrame(cur.fetchmany(100), columns=[c[0] for c in cur.description])
    finally:
        con.close()


def ask(prompt, as_json=False):
    client = genai.Client(api_key=st.secrets["GEMINI_API_KEY"])
    model = st.secrets.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
    config = {"response_mime_type": "application/json"} if as_json else None
    return client.models.generate_content(model=model, contents=prompt, config=config).text


def answer(question, history, schema):
    context = f"""PROJECT NOTES:
{project_notes()}

DATABASE (SQLite):
{schema}

RECENT CHAT:
{history}

QUESTION: {question}"""
    plan = json.loads(ask(f"""You are the assistant for an Olist e-commerce analytics project.
Reply with JSON only: {{"sql": "...", "reply": "..."}}.
If the question needs numbers from the data, put ONE SQLite SELECT query in "sql".
Otherwise leave "sql" empty and answer in "reply" using only the notes.
Politely refuse unrelated questions. Avoid double counting when joining
order items, payments and reviews (aggregate first).

{context}""", as_json=True))
    sql = plan.get("sql", "").strip()
    if not sql:
        return plan.get("reply", "I couldn't answer that."), "", None
    result = run_sql(sql)
    text = ask(f"""Answer the question in 2-4 plain sentences using only this query result.
Currency is Brazilian reais (R$). If the result is empty, say so.
Question: {question}
SQL: {sql}
Result (up to 100 rows):
{result.to_csv(index=False)}""")
    return text, sql, result


st.set_page_config(page_title="Talk to Olist Insights Bot", page_icon="🛍️")
st.title("🛍️ Ask me anything about Olist E-commerce Platform")
st.markdown("#### All the questions about dataset, answered in plain English")
st.caption("Explore sales, delivery and customer reviews. "
           "AI answers can be wrong, you may check the SQL shown with each one.")
with st.sidebar:
    st.header("📊 Project highlights")
    st.metric("Total orders", "99,441")
    st.metric("Item revenue", "R$ 13.59M")
    st.markdown("**Tools:** Excel Power Query, MySQL, Power BI, Gemini")
    st.link_button(
        "View project on GitHub",
        "https://github.com/pearl-ahuja/data-analytics-projects/tree/main/Olist%20Brazilian%20E-Commerce%20Project",
    )
    if st.button("Clear chat"):
        st.session_state.chat = []
        st.rerun()
schema = build_database()
st.session_state.setdefault("chat", [])

for role, content in st.session_state.chat:
    st.chat_message(role).write(content.replace("$", "\\$"))

examples = ["🏆 Top 5 categories by revenue",
            "🚚 How many orders arrived late?",
            "⭐ Do late orders get worse reviews?",
            "🧹 How was the data cleaned?"]
picked = st.pills("Try one:", examples) if not st.session_state.chat else None
question = st.chat_input("Ask a question", max_chars=300) or picked

if question:
    st.chat_message("user").write(question)
    with st.chat_message("assistant"), st.spinner("Checking the data..."):
        try:
            text, sql, result = answer(question, st.session_state.chat[-4:], schema)
        except Exception as e:
            print("Error:", e)  # visible in the Streamlit logs
            st.warning("I couldn't answer that. The free limit may be used up, "
                       "or the question needs rephrasing.")
            st.stop()
        st.write(text.replace("$", "\\$"))
        if sql:
            with st.expander("See the SQL and result"):
                st.code(sql, language="sql")
                st.dataframe(result)
    st.session_state.chat += [("user", question), ("assistant", text)]
