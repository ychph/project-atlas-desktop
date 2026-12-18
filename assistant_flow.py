"""Bounded evidence selection, deterministic reads, attributed answer."""

import http.client
import json
import os
import re
from typing import TypedDict
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field

from archive import rank
from catalog import APP, Budget, is_history, read, redact

SKILLS = {
    "变更复核": "incoming",
    "项目概览": "overview",
    "冗余复核": "redundancy",
    "文件溯源": "source",
    "项目归类": "classify",
}


class Choice(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    ids: list[int] = Field(max_length=40)


class State(TypedDict, total=False):
    used: list[int]
    calls: int
    selected: list[int]
    evidence: str
    answer: str


def endpoint(url):
    u = urlsplit(url)
    if (
        u.scheme != "http"
        or u.hostname not in ("127.0.0.1", "localhost", "::1")
        or u.username
        or u.password
        or u.path.rstrip("/") != "/v1"
        or u.query
        or u.fragment
    ):
        raise ValueError("首版仅支持本机 HTTP 地址，路径为 /v1")
    return "::1" if u.hostname == "::1" else "127.0.0.1", u.port or 80


def request(url, path, body=None):
    host, port = endpoint(url)
    conn = http.client.HTTPConnection(host, port, timeout=150)
    headers = {"Content-Type": "application/json"}
    if port == 1234 and (key := os.getenv("ATLAS_MODEL_KEY")):
        headers["Authorization"] = "Bearer " + key
    try:
        conn.request(
            "POST" if body else "GET",
            "/v1/" + path,
            json.dumps(body).encode() if body else None,
            headers,
        )
        res = conn.getresponse()
        if res.status != 200:
            raise ValueError(f"模型端点 HTTP {res.status}，请检查地址和模型")
        return json.loads(res.read(1024 * 1024))
    except (OSError, http.client.HTTPException) as ex:
        raise ValueError("未连接到本机模型，请检查端口或服务状态") from ex
    finally:
        conn.close()


def models(url):
    return [str(d["id"]) for d in request(url, "models")["data"][:100]]


def adapter(url, model):
    if not model.strip():
        raise ValueError("请先填写模型 ID 或读取列表")
    endpoint(url)

    def infer(system, prompt):
        extra = (
            {"chat_template_kwargs": {"enable_thinking": False}}
            if "qwen" in model.lower()
            else {}
        )
        data = request(
            url,
            "chat/completions",
            {
                "model": model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0.1,
                "max_tokens": 1600,
                **extra,
            },
        )
        s = data["choices"][0]["message"]["content"]
        if not isinstance(s, str) or not s.strip():
            raise ValueError("模型没有输出正文，请检查推理设置")
        answer = re.sub(r"<think>.*?</think>", "", s, flags=re.DOTALL).strip()[:5000]
        if not answer:
            raise ValueError("只收到推理内容，请调整模型的思考模式")
        return answer

    return infer


def check_category(result, targets, proof):
    first, _, reason = result.strip().partition("\n")
    m = re.fullmatch(r"上级\s*[=＝]\s*(\d{1,3}|待定)", first.strip())
    if m and m[1] == "待定":
        return "上级=待定\n" + reason
    possible = {int(i) for i in re.findall(r"(?m)^\((\d{1,3})\)", targets)}
    if not m or int(m[1]) not in possible:
        return "上级=待定\n未取得有效的上级编号，暂不预选。"
    if int(m[1]) == 0 and not re.search(
        r"(?<![非不])独立(?:项目|维护|立项|开发|仓库)|不隶属", proof
    ):
        return "上级=待定\n没有找到项目独立维护的明确依据。请核对上级是否在候选列表中。"
    if not re.search(r"\[\d+\]", reason):
        return "上级=待定\n缺少可核对的材料编号。"
    return f"上级={int(m[1])}\n" + reason


def run(
    items,
    skill,
    question,
    allow_sessions,
    focus,
    invoke,
    progress,
    report="",
    budget=None,
    targets="",
):
    budget = budget or Budget()
    for key in (
        "LANGCHAIN_TRACING_V2",
        "LANGSMITH_TRACING",
        "LANGCHAIN_TRACING",
        "LANGSMITH_OTEL_ENABLED",
    ):
        os.environ[key] = "false"
    from langgraph.graph import END, START, StateGraph
    from langsmith import tracing_context

    skill_dir = APP / "skills"
    common = (skill_dir / "common.md").read_text(encoding="utf8")
    guide = (skill_dir / f"{SKILLS[skill]}.md").read_text(encoding="utf8")
    research, sep, delivery = guide.partition("## 回答")
    if not sep or "## 取证" not in research:
        raise ValueError("技能文件缺少取证或回答规则")
    if skill == "变更复核":
        items = [e for e in items if e.pending_review and not is_history(e)]
        allow_sessions, focus = False, ""
    if skill == "冗余复核" and not report:
        raise ValueError("请先运行当前项目体检")
    if skill == "文件溯源" and not focus:
        raise ValueError("先在文件地图中选择文件，点击「交给助手」")
    available = [e for e in items if not is_history(e)]
    if focus and not any(e.path == focus for e in available):
        raise ValueError("指定文件不在当前项目内")
    tokens = set(re.findall(r"[\w.-]{2,}", question.casefold()))
    if focus:
        from pathlib import Path

        tokens.add(Path(focus).name.casefold())

    def score(e):
        text = (e.p.name + " " + e.brief).casefold()
        return (
            e.path != focus,
            not any(t in text for t in tokens),
            not (skill == "冗余复核" and e.path in report),
            rank(e),
        )

    sessions = sorted(
        [e for e in items if allow_sessions and e.kind == "会话"], key=score
    )[:4]
    pool = sorted(available, key=score)[: 40 - len(sessions)] + sessions
    if not pool:
        raise ValueError("无可分析材料")

    def describe(e):
        return (
            "授权历史线索"
            if is_history(e)
            else redact(
                str(e.p.relative_to(e.group)).replace("\\", "/")
                if e.group and e.p.is_relative_to(e.group)
                else "/".join(e.p.parts[-3:])
            )[-140:]
        )

    index = [
        {
            "id": i,
            "名称": describe(e),
            "类别": e.kind,
            "前文": redact(e.brief)[:100],
            "指定": e.path == focus,
        }
        for i, e in enumerate(pool, 1)
    ]
    base = {
        "任务": skill,
        "问题": redact(question[:800]),
        "候选": index,
        "当前工作文件总数": len(available),
    }
    if skill == "变更复核":
        for row, e in zip(index, pool):
            row["变更"] = e.change or "新增"
            row["当前归属"] = redact(e.inferred or e.group)[-140:]
    if skill == "冗余复核":
        for i, e in enumerate(pool, 1):
            report = report.replace(e.path, f"[{i}] {describe(e)}")
        base["体检"] = redact(report[:2200])
    if skill == "项目归类":
        base["可选上级"] = redact(targets)[:4400]

    def payload(state):
        return json.dumps(
            {**base, "已尝试编号": state["used"], "补读": state["evidence"]},
            ensure_ascii=False,
        )

    def plan(state):
        calls = state["calls"] + 1
        progress(f"模型 {calls}/{budget.rounds} · 选择补读证据")
        used = state["used"]
        count = min(budget.batch, budget.files - len(used))
        resp = invoke(
            common
            + "\n"
            + research
            + f"\n现在只进行取证。最多选择 {count} 个尚未补读的材料 id，先看文件，确需追溯意图时才选授权历史。"
            + '只输出 JSON 对象 {"ids":[1,2]}。证据已足或无值得补读项时输出 {"ids":[]}。不要输出理由或最终答案。',
            payload(state),
        )
        try:
            ids = Choice.model_validate_json(
                resp[resp.index("{") : resp.rindex("}") + 1]
            ).ids
            ids = list(
                dict.fromkeys(i for i in ids if 1 <= i <= len(pool) and i not in used)
            )
        except ValueError:
            ids = [] if used else list(range(1, min(3, len(available), len(pool)) + 1))
        if not used and skill == "项目归类" and available:
            preferred = next(
                (i for i, e in enumerate(pool, 1) if e.p.name.lower() == "readme.md"),
                None,
            )
            if preferred is not None:
                ids = list(dict.fromkeys([preferred] + ids))
        if not used and focus:
            ids = list(dict.fromkeys([1] + ids))
        return {"selected": ids[:count], "calls": calls}

    private_lines = set()

    def gather(state):
        texts = []
        for i in state["selected"]:
            e = pool[i - 1]
            progress("只读补证 · " + ("来源线索" if is_history(e) else e.p.name))
            try:
                room = 28000 - len(state["evidence"]) - sum(map(len, texts)) - 64
                if room <= 0:
                    break
                t = redact(read(e, min(budget.chars, room)))
                if is_history(e):
                    private_lines.update(t.splitlines())
            except Exception:
                t = ""
            texts.append(f"[{i}] " + (t or "仅元数据，未取得正文"))
        return {
            "used": state["used"] + state["selected"][: len(texts)],
            "evidence": state["evidence"] + "\n" + "\n".join(texts),
        }

    def more(state):
        if (
            not state["selected"]
            or len(state["evidence"]) >= 27936
            or state["calls"] >= budget.rounds - 1
            or len(state["used"]) >= min(len(pool), budget.files)
        ):
            return "answer"
        return "plan"

    def answer(state):
        progress(f"模型 {state['calls'] + 1}/{budget.rounds} · 归纳与标记不确定项")
        result = invoke(
            common
            + "\n"
            + delivery
            + "\n现在生成最终答案。只引用当前材料编号，格式 [1]，逐条引用。未补读的候选最多证明其名称与摘要。"
            "体检结论可标注[体检]。不输出完整候选表。授权历史只能释义。",
            payload(state),
        )
        result = (
            redact(result)
            .replace("补读回执", "核对记录")
            .replace("候选索引", "材料清单")
        )
        for sentence in private_lines.union({e.brief for e in sessions}):
            for line in re.split(r"[。！？\n]", sentence):
                line = line.strip()
                if len(line) >= 12:
                    result = result.replace(line, "[已省略会话原句]")
        valid = set(range(1, len(pool) + 1))
        refs = {int(n) for n in re.findall(r"\[(\d{1,6})\]", result)}
        if skill == "变更复核" and (not result.strip() or refs - valid):
            raise ValueError("复核结果为空或引用无效，本批仍待复核")
        if skill == "项目归类":
            result = check_category(result, base["可选上级"], state["evidence"])
            if refs - valid:
                result = "上级=待定\n模型引用了无效编号。"
        if skill == "冗余复核":
            result = (
                "文件关系（体检节选）\n"
                + base["体检"]
                + "\n\n用途分析（模型建议）\n"
                + result
            )
        if refs - valid:
            result += "\n\n注意：发现不存在的引用编号，请核对。"
        elif not refs and "[体检]" not in result:
            result += "\n\n提示：回答没有可核对的编号。"
        sources = "\n".join(
            f"[{i}] " + (describe(e) if is_history(e) else e.path)
            for i, e in enumerate(pool, 1)
            if i in refs or i in state["used"]
        )
        return {
            "answer": f"模型建议 · {skill} · {state['calls'] + 1} 次推理 · 补读 {len(state['used'])} 项 · 未人工核实\n{result}\n\n补读回执\n{state['used']}\n\n候选索引\n{sources}"
        }

    graph = StateGraph(State)
    for n, f in [("plan", plan), ("read", gather), ("answer", answer)]:
        graph.add_node(n, f)
    for a, b in [
        (START, "plan"),
        ("plan", "read"),
        ("answer", END),
    ]:
        graph.add_edge(a, b)
    graph.add_conditional_edges("read", more, ["plan", "answer"])
    with tracing_context(enabled=False):
        return graph.compile().invoke(
            {"selected": [], "calls": 0, "used": [], "evidence": ""},
            config={"recursion_limit": budget.rounds * 2 + 4},
        )["answer"]
