"""Task Chat adapter: one owner approval, never model-driven file mutations."""

from pathlib import Path
import sqlite3
from PySide6.QtWidgets import QInputDialog, QMessageBox

import batch_organize as batch
import model_profiles as mp
from workspace import Workspace


LABELS = {"archive": "旧版归档", "experiment": "实验归并", "detach": "独立分支"}


def settings(w):
    return (
        w.task_batch_scope.text(),
        str(w.task_project.currentData() or ""),
        w.task_destination.text(),
        w.task_batch_move.isChecked(),
    )


def reset(w):
    if hasattr(w, "task_batch_apply"):
        w.batch_pending = None
        w.task_batch_apply.setEnabled(False)


def propose(w):
    if w.job:
        return
    reset(w)
    scope, main, vault, move = settings(w)
    question = w.task_prompt.text().strip()
    if not scope or not main or not vault or not question or w.snapshot or w.dirty:
        w.task_transcript.appendPlainText(
            "\n请选择已保存主项目、整理范围、范围外的归档目录，再输入目标。"
        )
        return
    try:
        primary = w.model_for("批量整理")
        invoke = mp.adapter(primary)
    except ValueError as e:
        w.task_transcript.appendPlainText("\n请配置整理模型：" + str(e))
        return
    if not w.confirm_model_send(
        "整理要求、候选相对名称和分类证据（不会发送正文）", primary["url"]
    ):
        return
    selected = (scope, main, vault, move)
    w.task_transcript.appendPlainText(
        "\n你：" + question + "\n开始只读预览；不会搬动文件。"
    )

    def show(result):
        if w.task_mode.currentIndex() != 2 or settings(w) != selected:
            w.task_transcript.appendPlainText("\n范围已变化，已丢弃预览。")
            return
        rows = [f"方案：{result['message']}"]
        for item in result["items"]:
            verb = LABELS[item["action"]]
            status = "可执行" if item["status"] == "ready" else "跳过"
            rows.append(
                f"{status} · {verb} · {item['source']}"
                + (f" → {item['target']}" if item["target"] else "")
                + f"\n  {item['detail']}；规划依据：{item['reason']}"
            )
        if any(r["status"] == "ready" for r in result["items"]):
            rows.append("核对后点击「授权并执行预览」一次。受阻项不会强制执行。")
            w.batch_pending = (selected, result)
            w.task_batch_apply.setEnabled(True)
        else:
            rows.append("没有执行任何改动。")
        w.task_transcript.appendPlainText("\n" + "\n".join(rows))

    w.task_chat_job(
        "整理预览",
        lambda p: batch.plan(scope, main, vault, question, move, invoke, p),
        show,
    )


def reload_index(w):
    if w.dirty or w.snapshot:
        return
    try:
        storage = Workspace()
        cat = storage.load()
        if cat is not None and storage.version != w.storage.version:
            w.storage = storage
            w.install(cat, False)
            w.show_task_chat()
    except (OSError, ValueError, sqlite3.Error) as e:
        w.task_transcript.appendPlainText(
            "\n读取更新后的索引失败；记录已保留，请重开后核对：" + str(e)[:180]
        )


def apply(w):
    if w.job or not w.batch_pending:
        return
    selection, payload = w.batch_pending
    if (
        w.task_mode.currentIndex() != 2
        or settings(w) != selection
        or w.dirty
        or w.snapshot
    ):
        reset(w)
        QMessageBox.warning(
            w, "整理预览已失效", "范围或工作索引状态已变化，请重新生成预览。"
        )
        return
    valid = [row for row in payload["items"] if row["status"] == "ready"]
    names = "\n".join(
        f"{LABELS[row['action']]} · {Path(row['source']).name}" for row in valid
    )
    msg = (
        f"确认这一份计划（{len(valid)} 项）？本次授权只执行预览中的对象，不逐项询问。\n\n"
        f"范围：{selection[0]}\n主项目：{selection[1]}\n归档：{selection[2]}\n\n{names}\n\n"
        "只有通过校验的同盘实验包会搬动。旧版 ZIP 保留原件；分支只改索引。"
        "请确认没有未保存工作或依赖这些路径的训练、服务；遇到占用、冲突或版本变化会跳过。"
    )
    if (
        QMessageBox.question(
            w,
            "一次性授权批量整理",
            msg,
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        != QMessageBox.Yes
    ):
        return
    reset(w)  # single-use grant; failed operations require a fresh preview.

    def show(result):
        by = {"completed": "已完成", "skipped": "跳过", "conflict": "冲突"}
        rows = [f"\n批次 {result['batch']}"]
        for r in sorted(result["results"], key=lambda x: x["id"]):
            rows.append(
                f"{by[r['status']]} · {LABELS[r['action']]} · {r['source']}\n  {r['detail']}"
            )
        if result["moved"]:
            rows.append("已完成的实验路径同步到工作索引；中断或冲突项请按回执处理。")
        rows.append(
            "需要撤销时，从「审核与回退 → 批量整理」选择此批；已校验 ZIP 不会删除。"
        )
        w.task_transcript.appendPlainText("\n".join(rows))
        w.status.setText("批量整理完成，核对逐项回执")

    w.task_chat_job(
        "批量整理",
        lambda p: batch.apply(payload, p),
        show,
        on_finish=lambda: reload_index(w),
    )


def restore(w, batch_id=None):
    if w.job or w.dirty or w.snapshot:
        return
    try:
        rows = batch.batches()
    except (OSError, ValueError, RuntimeError) as e:
        w.task_transcript.appendPlainText("\n不能读取批次记录：" + str(e))
        return
    if not rows:
        w.task_transcript.appendPlainText("\n暂无批量整理记录。")
        return
    choices = {f"{stamp} · {name} · {uid}": uid for uid, stamp, name in rows}
    if batch_id is None:
        selection, ok = QInputDialog.getItem(
            w, "批量整理回退", "选择以前授权的批次", list(choices), 0, False
        )
        if not ok or selection not in choices:
            return
        uid = choices[selection]
    else:
        if batch_id not in choices.values():
            w.task_transcript.appendPlainText(
                "\n此批次已变更或暂不可读，请刷新审核记录。"
            )
            return
        uid = batch_id
    if (
        QMessageBox.question(
            w,
            "撤回批次",
            f"所选批次：{uid}\n\n按记录将本批移动的实验恢复到原位，并撤销仍可回退的索引变更。"
            "已确认基线、原位占用、内容改动一律保留，ZIP 不删除。继续？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        != QMessageBox.Yes
    ):
        return

    def show(result):
        labels = {
            "restored": "已恢复",
            "unchanged": "未变化",
            "conflict": "冲突，保留现场",
            "retained": "保留",
        }
        w.task_transcript.appendPlainText(
            "\n批次回退结果：\n"
            + (
                "\n".join(
                    f"{labels.get(state, state)} · {message}"
                    for state, message in result
                )
                or "没有可回退操作。"
            )
        )

    w.task_chat_job(
        "批次回退",
        lambda p: batch.rollback(uid, p),
        show,
        on_finish=lambda: reload_index(w),
    )


def recover(w):
    if w.job or w.dirty or w.snapshot:
        return

    def show(result):
        labels = {
            "restored": "已同步",
            "conflict": "冲突，保留现场",
            "retained": "已验证归档",
        }
        w.task_transcript.appendPlainText(
            "\\n中断恢复核对：\\n"
            + (
                "\\n".join(f"{labels[state]} · {msg}" for state, msg in result)
                or "未发现可同步的已执行记录；不自动开始未执行的动作。"
            )
        )

    w.task_chat_job(
        "同步中断记录",
        lambda p: batch.recover(p),
        show,
        on_finish=lambda: reload_index(w),
    )
