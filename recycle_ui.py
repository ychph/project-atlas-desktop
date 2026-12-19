"""Native Task Chat preview, confirmation and history for the Project Atlas recycle bin."""

import re
import sqlite3
from pathlib import Path
from PySide6.QtWidgets import QFileDialog, QInputDialog, QMessageBox

import batch_ui
import model_profiles as mp

MODE = 3


def engine():
    import recycle_batch

    return recycle_batch


def settings(w):
    return (
        w.task_recycle_scope.text(),
        str(w.task_project.currentData() or ""),
        w.task_prompt.text().strip(),
    )


def choose_scope(w):
    p = QFileDialog.getExistingDirectory(w, "选择本机整理范围", str(Path.home()))
    if p:
        w.task_recycle_scope.setText(p)


def reset(w):
    w.recycle_pending = None
    if hasattr(w, "task_recycle_apply"):
        w.task_recycle_apply.setEnabled(False)


def propose(w, local=False):
    if w.job:
        return
    reset(w)
    choice = settings(w)
    scope, main, prompt = choice
    if w.snapshot or w.dirty or not scope or not main or (not local and not prompt):
        w.task_transcript.appendPlainText(
            "\n请从已保存索引中选择主项目、包含它的本机整理范围。使用模型时还需输入要求。"
        )
        return
    try:
        primary = None if local else w.model_for("回收站")
        invoke = None if local else mp.adapter(primary)
    except ValueError as e:
        w.task_transcript.appendPlainText("\n请配置回收站规划模型：" + str(e))
        return
    if not local and not w.confirm_model_send(
        "整理请求、项目相对路径、索引文件数、大小和分类（不发送文件正文）",
        primary["url"],
    ):
        return
    if local:
        prompt = "本地检查旧版本和副本"
    w.task_transcript.appendPlainText(
        "\n你：" + prompt + "\n读取候选生成预览，不创建目录或移动文件。"
    )

    def show(payload):
        if (
            w.task_mode.currentIndex() != MODE
            or settings(w) != choice
            or w.dirty
            or w.snapshot
        ):
            w.task_transcript.appendPlainText("\n范围或要求已变化，已丢弃预览。")
            return
        lines = ["\n回收站预览：" + payload["message"]]
        lines.extend("受保护 · " + reason for reason in payload.get("excluded", []))
        lines.extend("未建议 · " + path for path in payload.get("unselected", []))
        for item in payload["items"]:
            state = "可执行" if item["status"] == "ready" else "跳过"
            dest = ("\n  → " + item["target"]) if item["target"] else ""
            lines.append(
                f"{state} · {item['source']}{dest}\n  {item['detail']}；规划依据：{item['reason']}"
            )
        if payload["items"]:
            import recycle_approval

            try:
                uid = recycle_approval.stage(payload)
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                lines.append("未保存待批准方案，也未改动项目：" + str(exc)[:250])
            else:
                w.recycle_pending = uid
                w.task_recycle_apply.setEnabled(True)
                ready = any(r["status"] == "ready" for r in payload["items"])
                lines.append(
                    "已保存为待批准方案。请在「审核与回退」选中后批准。"
                    if ready
                    else "已汇总为一份需核对记录。审核页选择「需核对」查看原因。"
                )
        else:
            lines.append("没有可执行项，未改动文件。")
        w.task_transcript.appendPlainText("\n".join(lines))

    def preview(cb):
        try:
            return engine().plan(scope, main, prompt, invoke, cb)
        except engine().ERRORS as exc:
            return dict(message="无法生成待批准方案：" + str(exc)[:250], items=[])

    w.task_chat_job("回收站预览", preview, show)


def open_queue(w):
    if not w.job:
        w.open_review("回收站")


def apply(w):
    """Compatibility entry: open the review hub; previews never apply directly."""
    open_queue(w)


def approve(w, ids):
    import recycle_approval

    def show(outputs):
        labels = {
            "completed": "已移入回收站",
            "skipped": "跳过",
            "conflict": "冲突",
            "partial": "部分完成",
            "rejected": "未执行",
        }
        lines = ["\n批量批准结果："]
        for result in outputs:
            status = result.get("status", "")
            lines.append(
                f"{labels.get(status, status)} · {result['batch']} · {result.get('detail', '')}"
            )
            for row in result.get("results", []):
                target = (" → " + row["target"]) if row.get("target") else ""
                row_state = row.get("status", "")
                lines.append(
                    f"  {labels.get(row_state, row_state)} · {row['source']}{target}\n    {row.get('detail', '')}"
                )
        lines.append("还原仍按签名批次办理；从「审核与回退 → 回收站」查看。")
        w.task_transcript.appendPlainText("\n".join(lines))

    def run(progress):
        try:
            return recycle_approval.approve(ids, progress)
        except recycle_approval.MoveHold as exc:
            return [
                dict(
                    batch="本次选择",
                    status="rejected",
                    results=[],
                    detail=str(exc)[:500],
                )
            ]

    w.task_chat_job(
        "批量批准回收方案", run, show, on_finish=lambda: batch_ui.reload_index(w)
    )


def _report(w, title, result):
    labels = {
        "restored": "已处理",
        "unchanged": "未变化",
        "conflict": "冲突，保留现场",
        "skipped": "跳过",
        "retained": "保留",
    }
    details = "\n".join(f"{labels.get(state, state)} · {msg}" for state, msg in result)
    w.task_transcript.appendPlainText(
        f"\n{title}：\n" + (details or "没有可处理的记录。")
    )


def restore(w, batch_id=None):
    if w.job or w.dirty or w.snapshot:
        return
    try:
        rows = engine().batches()
    except (OSError, ValueError, RuntimeError) as exc:
        w.task_transcript.appendPlainText("\n无法读取回收站记录：" + str(exc))
        return
    choices = {f"{stamp} · {name} · {uid}": uid for uid, stamp, name in rows}
    if not choices:
        w.task_transcript.appendPlainText("\n暂无回收站批次。")
        return
    if batch_id is None:
        name, ok = QInputDialog.getItem(
            w, "回收站记录", "选择要还原的批次", list(choices), 0, False
        )
        if not ok or name not in choices:
            return
    else:
        name = next((label for label, uid in choices.items() if uid == batch_id), None)
        if not name:
            w.task_transcript.appendPlainText(
                "\n此批次已变更或暂不可读，请刷新审核记录。"
            )
            return
    if (
        QMessageBox.question(
            w,
            "还原回收站批次",
            f"还原以下批次中的项目目录？\n{name}\n\n"
            "仅尝试恢复到登记的原路径；不会覆盖，遇冲突保留现场。",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        != QMessageBox.Yes
    ):
        return
    uid = choices[name]
    w.task_chat_job(
        "还原回收站批次",
        lambda cb: engine().restore(uid, cb),
        lambda rows: _report(w, "回收站还原结果", rows),
        on_finish=lambda: batch_ui.reload_index(w),
    )


def recover(w):
    if w.job or w.dirty or w.snapshot:
        return
    w.task_chat_job(
        "同步回收站记录",
        lambda cb: engine().recover(cb),
        lambda rows: _report(w, "已发生动作的同步结果", rows),
        on_finish=lambda: batch_ui.reload_index(w),
    )


def cleanup_family(prompt):
    """Match explicit old-release cleanup only. No file permissions are granted."""
    if not (
        re.search(r"删除|删掉|清理|回收|移除", prompt)
        and re.search(r"(?:只|仅)?保留(?:最)?新(?:版|的)", prompt)
        and not re.search(r"不要|别删|不删|禁止|暂不|能否|是否|怎么|如何|[？?]", prompt)
    ):
        return None
    name = r"([a-zA-Z][a-zA-Z0-9_.-]{0,79})"
    marker = r"(?:老版本|旧版本|老版|旧版)"
    found = re.search(marker + r"\s*" + name, prompt) or re.search(
        name + r"\s*(?:的)?(?:所有|全部)?" + marker, prompt
    )
    return found[1].strip("-_.").casefold() if found else None


def family_preview(w, source, prompt, family):
    if w.job or w.snapshot or w.dirty:
        w.task_transcript.appendPlainText("请在任务结束后使用已保存的工作索引。")
        return
    w.task_transcript.appendPlainText(
        "\n你："
        + prompt
        + "\n本地检查 · 仅检查所选项目下同名版本目录并提交审核，不移动、不删除。"
    )
    w.task_prompt.clear()
    w.reset_task_grants()

    def work(progress):
        plan = engine().plan(source, source, prompt, None, progress, family=family)
        if plan["items"]:
            import recycle_approval

            recycle_approval.stage(plan)
        return plan

    def show(plan):
        lines = [plan["message"]]
        if plan.get("retained"):
            lines.append("所选目录内保留的最高版本：" + "、".join(plan["retained"]))
        ready = any(r["status"] == "ready" for r in plan["items"])
        for r in plan["items"]:
            lines.append(
                ("可批准" if r["status"] == "ready" else "需核对")
                + " · "
                + Path(r["source"]).name
                + " · "
                + r["detail"]
            )
        if plan["items"]:
            lines.append("审核与回退 → 回收站 → " + ("待批准" if ready else "需核对"))
        lines.append("实际移动 0 项，删除 0 项。未编号的目录不参与版本筛选。")
        w.task_transcript.appendPlainText("\n".join(lines))

    w.task_chat_job("旧版本本地检查", work, show)
