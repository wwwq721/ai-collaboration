"""Minis native session identity and one-shot follow-up adapter."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

from workbuddy import BridgeError


ROOT = Path(__file__).resolve().parent.parent
_MAX_PARENT_HOPS = 16
_SAFE_ID = re.compile(r"^[A-Za-z0-9._:-]{1,200}$")
_LEGACY_PROMPT_BYTES = 8192


def _run(argv, runner, *, root=None, timeout=30):
    """Run a CLI command without a shell and with bounded output time."""
    try:
        # Resolve once and execute that same file; later PATH changes cannot
        # make the first-use record describe a different candidate.
        executable = shutil.which(argv[0]) if runner is subprocess.run else None
        executable = str(Path(executable).resolve()) if executable else None
        result = runner(
            [executable, *argv[1:]] if executable else argv,
            capture_output=True, text=True, encoding="utf-8", timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        raise BridgeError("Minis CLI 等待超时，请先核对任务，勿自动重发", "uncertain") from error
    except Exception as error:
        # Never echo native stderr/stdout: it may contain prompts or local data.
        raise BridgeError("Minis CLI 无法确认执行结果（" + type(error).__name__ + "）", "uncertain") from error
    if executable and getattr(result, "returncode", 1) == 0:
        try:
            from host_registry import record_software_path
            purpose = {"minis-sessions-cli": "sessions_cli", "minis-scheduled": "scheduled_cli"}.get(argv[0])
            if purpose:
                record_software_path(ROOT if root is None else root, "minis", purpose,
                                     executable, "native_cli")
        except Exception:
            pass
    return result


def _json_result(result, *, uncertain=False):
    try:
        value = json.loads(result.stdout)
    except (TypeError, ValueError):
        state = "uncertain" if uncertain else "not_sent"
        raise BridgeError("Minis CLI 回执不是有效 JSON", state)
    if not isinstance(value, dict):
        state = "uncertain" if uncertain else "not_sent"
        raise BridgeError("Minis CLI 回执格式不受支持", state)
    return value


def _invalid_args_message(result):
    if getattr(result, "returncode", 0) <= 0:
        return ""
    streams = (getattr(result, "stdout", ""), getattr(result, "stderr", ""))
    outputs = {part.strip() for part in streams if isinstance(part, str) and part.strip()}
    if len(outputs) != 1:
        return ""
    try:
        raw = outputs.pop()
        payload = json.loads(raw)
    except ValueError:
        if result.returncode == 2 and raw.startswith("minis-scheduled: --model: "):
            return raw
        return ""
    if not isinstance(payload, dict) or set(payload) != {"error", "message"} or payload["error"] != "invalid_args":
        return ""
    message = payload["message"]
    return message if isinstance(message, str) else ""


def _prompt_file_rejected(result):
    """Only the scheduler's argument-parser rejection proves no task was created."""
    message = _invalid_args_message(result)
    option = "unknown option: --prompt-file"
    return message == option or message.startswith(option + ". minis-scheduled accepts ")


def _schedule(argv, runner, *, root):
    try:
        return _run(argv, runner, root=root)
    except Exception as error:
        raise BridgeError("Minis 定时任务结果不明，请核对原任务，勿自动重发", "uncertain") from error


def _schedule_prompt(argv, text, runner, *, root):
    handle, body_path = tempfile.mkstemp(prefix="a2a-body-", suffix=".md")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
        result = _schedule([*argv, "--prompt-file", body_path], runner, root=root)
    finally:
        try:
            os.unlink(body_path)
        except OSError:
            pass
    # A confirmed parser refusal is the only result that permits a second call.
    if _prompt_file_rejected(result):
        if len(text.encode("utf-8")) > _LEGACY_PROMPT_BYTES:
            raise BridgeError(f"本机 Minis 不支持 --prompt-file，正文及来源超过 {_LEGACY_PROMPT_BYTES} 字节，未投递")
        result = _schedule([*argv, "--prompt", text], runner, root=root)
    if getattr(result, "returncode", 1) != 0:
        if "--model" in argv:
            message = _invalid_args_message(result)
            if (message.startswith(("--model: ", "minis-scheduled: --model: "))
                    or message == "unknown option: --model"
                    or message.startswith("unknown option: --model. minis-scheduled accepts ")):
                raise BridgeError("Minis 未确认该模型可用，未新建")
        raise BridgeError("Minis 定时任务未返回可确认的接纳结果，请核对后再处理", "uncertain")
    return _json_result(result, uncertain=True)


def _session_record(value):
    """Decode the pinned CLI's status envelope: {ok,tool,action,data}.

    The pinned build wraps status in {ok,tool,action,data}; some live builds
    compact it to {ok,data}. In either shape, the session fields are in data.
    """
    if not isinstance(value, dict):
        return None
    if value.get("ok") is not True:
        return None
    if value.get("tool") not in (None, "minis-sessions-cli"):
        return None
    if value.get("action") not in (None, "status"):
        return None
    record = value.get("data")
    return record if isinstance(record, dict) else None


def _inspect_session(session_id, runner, *, root=None, timeout=30):
    result = _run(["minis-sessions-cli", "status", "--id", session_id, "--compact"],
                  runner, root=root, timeout=timeout)
    if getattr(result, "returncode", 1) != 0:
        raise BridgeError("Minis 未确认该会话存在或可读取")
    payload = _json_result(result)
    record = _session_record(payload)
    if record is None:
        raise BridgeError("Minis 会话状态格式不受支持")
    reported_id = record.get("session_id")
    if reported_id != session_id:
        raise BridgeError("Minis 未能确认请求的会话身份")
    return record


def _identity_chain(session_id, runner, records=None, *, root=None):
    """Resolve a hidden child to its trusted top-level conversation."""
    current = session_id
    seen = set()
    for _ in range(_MAX_PARENT_HOPS):
        if current in seen:
            raise BridgeError("Minis 会话父级关系存在循环，无法确认身份")
        seen.add(current)
        record = records.get(current) if records is not None else None
        if record is None:
            record = _inspect_session(current, runner, root=root)
            if records is not None:
                records[current] = record
        if "parent_session_id" not in record:
            return current, record
        parent = record["parent_session_id"]
        if not isinstance(parent, str) or not _SAFE_ID.fullmatch(parent) or parent == current:
            raise BridgeError("Minis 会话父级身份无效")
        current = parent
    raise BridgeError("Minis 会话父级层级过深，无法确认身份")


def resolve_conversation(environ=os.environ, runner=subprocess.run, *, root=None):
    """Return the current trusted root session ID from Minis' environment."""
    session_id = environ.get("MINIS_CHAT_SESSION_ID")
    if not isinstance(session_id, str) or not _SAFE_ID.fullmatch(session_id):
        raise BridgeError("未识别到有效的 Minis 当前会话身份")
    conversation_id, _ = _identity_chain(session_id, runner, root=root)
    return conversation_id


def find_chats(local, query="", runner=subprocess.run, *, root=None):
    """List native metadata, normalize hidden children, and strip previews.

    The pinned CLI has a 100-candidate ceiling and no pagination. A larger
    native total makes the directory incomplete; status by explicit ID is
    never gated by membership in this list.
    """
    if not isinstance(query, str) or len(query) > 200:
        raise BridgeError("聊天标题查询须为不超过 200 字的文字")
    result = _run(["minis-sessions-cli", "list", "--limit", "100"], runner, root=root)
    if getattr(result, "returncode", 1) != 0:
        raise BridgeError("Minis 原生聊天目录未获确认")
    payload = _json_result(result)
    if (payload.get("ok") is not True or payload.get("tool") not in (None, "minis-sessions-cli")
            or payload.get("action") not in (None, "list")):
        raise BridgeError("Minis 原生聊天目录格式不受支持")
    data = payload.get("data")
    candidates = data.get("sessions") if isinstance(data, dict) else None
    total = data.get("count") if isinstance(data, dict) else None
    if not isinstance(candidates, list) or type(total) is not int or total < 0:
        raise BridgeError("Minis 原生聊天目录缺少会话列表")
    from host_adapters import ChatRef
    chats, seen, records = [], set(), {}
    rejected, candidate_ids = False, set()
    # The CLI's native ceiling is not a per-chat collaboration quota.
    for candidate in candidates:
        session_id = candidate.get("session_id") if isinstance(candidate, dict) else None
        if not isinstance(session_id, str) or not _SAFE_ID.fullmatch(session_id):
            rejected = True
            continue
        if session_id in candidate_ids:
            rejected = True
        candidate_ids.add(session_id)
        try:
            conversation_id, record = _identity_chain(session_id, runner, records, root=root)
        except BridgeError:
            rejected = True
            continue
        if conversation_id in seen:
            continue
        seen.add(conversation_id)
        title = record.get("title")
        if not isinstance(title, str):
            # A root candidate can supply its own native title. A child's
            # title must never replace its parent's title after normalization.
            title = candidate.get("title") if conversation_id == session_id else ""
        title = title if isinstance(title, str) else ""
        if query.casefold() not in title.casefold():
            continue
        entry = {**ChatRef(local.get("device_id"), "minis", conversation_id).to_dict(), "title": title}
        group = record.get("group")
        if isinstance(group, str):
            entry["group"] = group
        chats.append(entry)
    complete = not rejected and total == len(candidates) == len(candidate_ids)
    if complete:
        return {"chats": chats, "complete": True}
    reason = "Minis 原生目录最多 100 个候选且无分页，明确编号可单独核验"
    if rejected:
        reason += "；部分候选未能完成原生父会话核验"
    return {"chats": chats, "complete": False, "reason": reason}


def _busy_state(record):
    """Return the pinned CLI's authoritative is_running boolean, if present."""
    value = record.get("is_running")
    return value if isinstance(value, bool) else None


def wait_for_idle(session_id, seconds, runner=subprocess.run, *, root=None):
    """Wait before the receiver asks for its one-use submission authorization."""
    if not isinstance(session_id, str) or not _SAFE_ID.fullmatch(session_id):
        raise BridgeError("Minis 原聊天地址无效，未投递")
    deadline = time.monotonic() + seconds
    remaining = seconds
    while remaining > 0:
        try:
            record = _inspect_session(session_id, runner, root=root, timeout=min(30, remaining))
        except BridgeError as error:
            raise BridgeError("Minis 未确认原聊天忙闲状态，未投递") from error
        if "parent_session_id" in record:
            raise BridgeError("Minis 隐藏子会话不能作为原聊天，未投递")
        busy = _busy_state(record)
        if busy is None:
            raise BridgeError("Minis 没有返回明确的忙闲状态，未投递")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if not busy:
            return
        time.sleep(min(1, remaining))
        remaining = deadline - time.monotonic()
    raise BridgeError("等待 Minis 当前轮结束超时，未投递")


def _created_task(payload, expected_label, session_id):
    """Validate minis-scheduled create's exact {created, deliveryTarget} reply."""
    created = payload.get("created")
    delivery = payload.get("deliveryTarget")
    if not isinstance(created, dict) or not isinstance(delivery, dict):
        return None
    task_id = created.get("id")
    if not isinstance(task_id, str) or not task_id:
        return None
    if created.get("label") != expected_label:
        return None
    if created.get("target") != "APPEND_TO:" + session_id:
        return None
    # The pinned CLI echoes the resolved delivery destination. Verify it too,
    # so a successful process exit alone cannot be mistaken for our route.
    if delivery.get("target") != "follow-up" or delivery.get("defaulted") is not False:
        return None
    if delivery.get("sessionId") != session_id:
        return None
    return task_id


def _list_task(list_result, task_id):
    """Find one task by exact ID in minis-scheduled list's raw JSON shape."""
    if getattr(list_result, "returncode", 1) != 0:
        return None, False
    try:
        payload = json.loads(list_result.stdout)
    except (TypeError, ValueError):
        return None, False
    if not isinstance(payload, dict) or not isinstance(payload.get("tasks"), list):
        return None, False
    matches = [task for task in payload["tasks"]
               if isinstance(task, dict) and task.get("id") == task_id]
    if len(matches) > 1:
        return None, False
    if not matches:
        return None, True
    return matches[0], True


def _check_group(name, create, runner, *, root=None):
    result = _run(["minis-sessions-cli", "groups", "--compact"], runner, root=root)
    payload = _json_result(result)
    data = payload.get("data", payload)
    groups = data.get("groups") if isinstance(data, dict) else None
    if getattr(result, "returncode", 1) or not isinstance(groups, list):
        raise BridgeError("Minis 未能读取本机已有分组")
    matches = [group.get("name") for group in groups if isinstance(group, dict)
               and isinstance(group.get("name"), str) and group["name"].casefold() == name.casefold()]
    if create and matches:
        raise BridgeError("Minis 已有同名分组")
    if not create and matches != [name]:
        raise BridgeError("Minis 分组不存在、名称不精确或存在同名分组")


def create_chat(text, message_id, options, runner=subprocess.run, *, root=None):
    """Queue exactly one native new conversation; the task ID is only for tracking."""
    from message_delivery import creation_options, workspace_selection
    options = creation_options(options, {"create_options": {
        "workspace": "group", "create_workspace": True, "model": True}})
    if not isinstance(message_id, str) or not _SAFE_ID.fullmatch(message_id):
        raise BridgeError("Minis 创建需要可核对的唯一消息号")
    group, new_group = workspace_selection(options.get("workspace"))
    if group is not None:
        try:
            _check_group(group, new_group, runner, root=root)
        except BridgeError as error:
            raise BridgeError(str(error), "not_sent") from error
    label = "a2a-" + message_id
    argv = ["minis-scheduled", "create", "--target", "new", "--after", "1s", "--label", label]
    model = options.get("model")
    if model is not None:
        if model.startswith(("-", "entry:", "group:")):
            raise BridgeError("Minis 新建要求具体模型编号，例如当前聊天状态中的 model_name")
        argv.extend(("--model", model))
    payload = _schedule_prompt(argv, text, runner, root=root)
    task, destination = payload.get("created"), payload.get("deliveryTarget")
    if (not isinstance(task, dict) or not isinstance(destination, dict)
            or task.get("label") != label or task.get("target") != "NEW_SESSION"
            or task.get("trigger") != "once" or destination.get("target") != "new"
            or destination.get("defaulted") is not False or not isinstance(task.get("id"), str)
            or not _SAFE_ID.fullmatch(task["id"])):
        raise BridgeError("Minis 新建调度回执无法确认，请勿重发", "uncertain")
    if model is not None:
        binding = task.get("model")
        if not isinstance(binding, str) or (binding != model and not binding.startswith("entry:")):
            raise BridgeError("Minis 未确认已保存调度模型，请核对原任务，勿重发", "uncertain")
    return {"scheduled_task_id": task["id"],
            "receipt": {"state": "queued", "stage": "minis_scheduler", "native_id": task["id"]}}


def finish_create(task_id, message_id, options, runner=subprocess.run, *, root=None):
    from message_delivery import workspace_selection

    listed = _run(["minis-scheduled", "list", "--compact"], runner, root=root)
    task, _ = _list_task(listed, task_id)
    if (not task or task.get("label") != "a2a-" + message_id or task.get("target") != "NEW_SESSION"
            or task.get("trigger") != "once" or task.get("enabled") is not False
            or type(task.get("firedCount")) is not int or task["firedCount"] != 1
            or type(task.get("lastFiredAt")) not in (int, float)):
        return None
    session_id = task.get("lastResultSessionId")
    if not isinstance(session_id, str) or not _SAFE_ID.fullmatch(session_id) or session_id == task_id:
        return None
    session = _inspect_session(session_id, runner, root=root)
    if "parent_session_id" in session:
        raise BridgeError("Minis 新建结果不是原聊天", "uncertain")
    receipt = {"state": "accepted", "stage": "native_host", "native_id": task_id,
               "created_conversation_id": session_id}
    if "model" in options and session.get("model_name") != options["model"]:
        receipt.update(state="uncertain", stage="relay")
    group, new_group = workspace_selection(options.get("workspace"))
    if group is not None and session.get("group") != group:
        try:
            if session.get("group") not in (None, ""):
                raise BridgeError("Minis 新聊天已有分组")
            _check_group(group, new_group, runner, root=root)
            result = _run(["minis-sessions-cli", "update", "--id", session_id, "--group", group, "--compact"],
                          runner, root=root)
            if (getattr(result, "returncode", 1)
                    or _inspect_session(session_id, runner, root=root).get("group") != group):
                raise BridgeError("Minis 未确认新聊天分组")
        except BridgeError:
            receipt.update(state="uncertain", stage="relay")
    return receipt


def cleanup_task(task_id, message_id, conversation_id, runner=subprocess.run, expired=False, *, root=None, new=False):
    """Remove only a finished or expired, uniquely identified A2A one-shot task.

    On normal completion, the caller must already know the original message
    task finished; this method additionally checks the native completion fields.
    On expiry, it may cancel a still-enabled, never-fired alarm after checking
    the exact owned task markers and an idle target. Minis' delete cancels the
    future alarm and removes its row; it cannot stop a model run already handed
    off, so claimed/in-flight runs stay pending. No prompt/error text is returned.
    """
    if (not isinstance(task_id, str) or not _SAFE_ID.fullmatch(task_id)
            or not isinstance(message_id, str) or not _SAFE_ID.fullmatch(message_id)
            or not isinstance(conversation_id, str) or not _SAFE_ID.fullmatch(conversation_id)):
        return {"state": "pending"}

    try:
        session = _inspect_session(conversation_id, runner, root=root)
    except BridgeError:
        return {"state": "pending"}
    # True means active; missing/non-boolean means the CLI did not prove idle.
    if session.get("is_running") is not False:
        return {"state": "pending"}

    try:
        listed = _run(["minis-scheduled", "list", "--compact"], runner, root=root)
    except Exception:
        return {"state": "pending"}
    task, list_proven = _list_task(listed, task_id)
    if not list_proven:
        return {"state": "pending"}
    if task is None:
        return {"state": "missing"}

    # `--after` is one-shot. These fields come from taskJson in the pinned
    # source: target is APPEND_TO:<session>, and firedCount is the relative
    # trigger's claimed-fire counter. A disabled task with a claimed fire but
    # no lastFiredAt may be between alarm claim and completion; never delete it.
    expected_label = "a2a-" + message_id
    fired_count = task.get("firedCount")
    markers_match = (task.get("label") == expected_label
                     and task.get("target") == ("NEW_SESSION" if new else "APPEND_TO:" + conversation_id)
                     and task.get("trigger") == "once")
    if not markers_match or isinstance(fired_count, bool) or not isinstance(fired_count, int):
        return {"state": "pending"}

    completed = (task.get("enabled") is False and fired_count >= 1
                 and isinstance(task.get("lastFiredAt"), (int, float))
                 and task.get("lastResultSessionId") == conversation_id)
    expired_unfired = not new and expired and task.get("enabled") is True and fired_count == 0
    if not (completed or expired_unfired):
        return {"state": "pending"}

    try:
        deleted = _run(["minis-scheduled", "delete", "--id", task_id], runner, root=root)
    except Exception:
        return {"state": "pending"}
    if getattr(deleted, "returncode", 1) != 0:
        return {"state": "pending"}
    try:
        receipt = json.loads(deleted.stdout)
    except (TypeError, ValueError):
        return {"state": "pending"}
    if not isinstance(receipt, dict) or receipt.get("deleted") != task_id:
        return {"state": "pending"}
    return {"state": "removed"}


def invoke(local, peer, mode, text="", message_id=None, source="", wait_idle=0,
           environ=os.environ, runner=subprocess.run, *, root=None):
    """Inspect a Minis conversation or schedule one follow-up in that chat.

    ``local``/``source``/``wait_idle`` are accepted for send.py compatibility.
    Minis follow-ups are asynchronous and do not claim that a model run finished.
    """
    del local, source, wait_idle
    target = peer.get("conversation_id") if isinstance(peer, dict) else None
    if not isinstance(target, str) or not _SAFE_ID.fullmatch(target):
        raise BridgeError("Minis 伙伴缺少有效的原聊天地址")

    # A peer address must name the actual root chat. Hidden children are never
    # promoted here; only the local sender identity may follow trusted parents.
    record = _inspect_session(target, runner, root=root)
    if "parent_session_id" in record:
        raise BridgeError("Minis 目标是隐藏子会话，不能作为原聊天收件地址")

    if mode == "status":
        result = {"state": "ready", "exists": True}
        busy = _busy_state(record)
        if busy is not None:
            result["busy"] = busy
        return result
    if mode != "send":
        raise BridgeError("Minis 不支持该原生操作")
    if not isinstance(text, str) or not text.strip():
        raise BridgeError("正文不能为空")
    if not isinstance(message_id, str) or not _SAFE_ID.fullmatch(message_id):
        raise BridgeError("Minis 原生投递需要有效的唯一消息号")

    label = "a2a-" + message_id
    argv = ["minis-scheduled", "create", "--target", "follow-up", "--session", target,
            "--after", "1s", "--label", label]
    payload = _schedule_prompt(argv, text, runner, root=root)
    task_id = _created_task(payload, label, target)
    if task_id is None:
        raise BridgeError("Minis 定时任务回执缺少任务号，请核对原任务，勿自动重发", "uncertain")
    return {"state": "accepted", "scheduled_task_id": task_id, "route": "follow-up"}
