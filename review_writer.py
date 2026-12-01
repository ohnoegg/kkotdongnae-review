"""Run a ChatGPT-authenticated Codex worker for the local review queue."""

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from review_batch import BATCH_SIZES, load_rules
from review_queue import ReviewQueue


CODEX_SETTINGS = {
    "forced_login_method": '"chatgpt"',
    "model_provider": '"openai"',
    "approval_policy": '"never"',
    "web_search": '"disabled"',
    "project_doc_max_bytes": "0",
    "shell_environment_policy.inherit": '"none"',
    "mcp_servers": "{}",
    "agents.enabled": "false",
    "features.multi_agent": "false",
    "features.shell_tool": "false",
    "features.apps": "false",
    "features.hooks": "false",
    "features.plugins": "false",
    "features.remote_plugin": "false",
    "features.memories": "false",
    "features.skill_search": "false",
}
CODEX_ENVIRONMENT = ("PATH", "HOME", "CODEX_HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR")
RUN_TIMEOUT = 540


class CodexRunError(RuntimeError):
    pass


class CodexRateLimitError(CodexRunError):
    pass


class CodexIncompleteError(CodexRunError):
    pass


def _raise_on_rate_limit(output):
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") in ("error", "turn.failed"):
            detail = line.casefold()
            if any(marker in detail for marker in ("usage limit", "rate limit", "rate_limit", "usage_limit", "429")):
                raise CodexRateLimitError("Codex reported a usage or rate limit")


def _reported_usage(output):
    turns = []
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
            turns.append(event["usage"])
    if not turns:
        return None

    totals = {}
    for field in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens"):
        values = [turn.get(field) for turn in turns]
        totals[field] = sum(values) if all(type(v) is int and v >= 0 for v in values) else None
    if totals["input_tokens"] is None or totals["output_tokens"] is None:
        return None
    return totals


def _extract_final_response(output):
    thread_id = None
    turn_started = False
    turn_completed = False
    final_message = None
    for line in output.split("\n"):
        if not line.strip():
            continue
        event = json.loads(line)
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            raise CodexRunError("Codex emitted an invalid execution event")
        event_type = event.get("type")
        if not turn_completed and event_type == "thread.started" and thread_id is None:
            thread_id = event.get("thread_id")
            if not isinstance(thread_id, str) or not thread_id:
                raise CodexRunError("Codex did not report a thread identifier")
        elif not turn_completed and event_type == "turn.started" and thread_id and not turn_started:
            turn_started = True
        elif not turn_completed and turn_started and event_type in {"item.started", "item.updated", "item.completed"}:
            item = event.get("item", {})
            if not isinstance(item, dict) or item.get("type") not in ("agent_message", "reasoning"):
                raise CodexRunError("Codex emitted a tool call or an unsupported item")
            if event_type == "item.completed" and item["type"] == "agent_message":
                final_message = item.get("text")
        elif not turn_completed and turn_started and event_type == "turn.completed":
            turn_completed = True
        elif event_type in {"error", "turn.failed"}:
            raise CodexRunError("Codex reported an execution failure")
        else:
            raise CodexRunError("Codex emitted an unexpected execution event")
    if not turn_completed or not isinstance(final_message, str) or not final_message.strip():
        raise CodexIncompleteError("Codex did not complete the turn with a final response")
    return thread_id, final_message


def _codex_environment():
    return {name: os.environ[name] for name in CODEX_ENVIRONMENT if name in os.environ}


def available_codex_models(directory):
    try:
        result = subprocess.run(
            ["codex", "debug", "models", "-c", 'forced_login_method="chatgpt"', "-c", 'model_provider="openai"'],
            capture_output=True, encoding="utf-8", cwd=directory, env=_codex_environment(), timeout=30,
        )
    except subprocess.TimeoutExpired as error:
        raise CodexRunError("The ChatGPT model catalog did not respond within 30 seconds") from error
    if result.returncode:
        raise CodexRunError("Could not read the ChatGPT model catalog")
    return [entry for entry in json.loads(result.stdout)["models"] if entry.get("visibility") == "list"]


def _run_codex(directory, schema_path, prompt, model, *, timeout=RUN_TIMEOUT, stop=None,
               speed_tier=None, reasoning_effort=None, on_usage=None):
    command = [
        "codex", "exec", "--ignore-user-config", "--strict-config", "--skip-git-repo-check",
        "--sandbox", "read-only", "--ephemeral", "--json", "--output-schema", str(schema_path),
    ]
    for key, value in CODEX_SETTINGS.items():
        command.extend(("-c", f"{key}={value}"))
    if model:
        command.extend(("--model", model))
    if speed_tier in ("fast", "ultrafast"):
        command.extend(("-c", f"service_tier={json.dumps(speed_tier)}"))
    if reasoning_effort:
        command.extend(("-c", f"model_reasoning_effort={json.dumps(reasoning_effort)}"))
    command.append("-")
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, encoding="utf-8", cwd=directory, env=_codex_environment()) as process:
        deadline = time.monotonic() + timeout
        output = None
        try:
            while (remaining := deadline - time.monotonic()) > 0 and (stop is None or not stop.is_set()):
                try:
                    output, _ = process.communicate(prompt, timeout=remaining if stop is None else min(1, remaining))
                    break
                except subprocess.TimeoutExpired:
                    prompt = None
            else:
                raise CodexIncompleteError("Codex did not complete before the run stopped or reached its deadline")
        finally:
            if output is None:
                if process.poll() is None:
                    process.kill()
                output, _ = process.communicate()
            if output and on_usage is not None:
                usage = _reported_usage(output)
                if usage is not None:
                    on_usage(usage)
        _raise_on_rate_limit(output)
        if process.returncode != 0:
            raise CodexRunError(f"Codex exited with status {process.returncode}; check ChatGPT login and connectivity")
        return _extract_final_response(output)


def write_batch(queue, rules, schema_path, batch_size, model, *, after_batch_id=0, timeout=RUN_TIMEOUT, stop=None,
                speed_tier=None, reasoning_effort=None):
    lease = queue.claim(batch_size, after_batch_id=after_batch_id)
    saved = False
    try:
        prompt = rules.build_prompt(lease.assignments)
        thread_id, response = _run_codex(schema_path.parent, schema_path, prompt, model, timeout=timeout, stop=stop,
                                         speed_tier=speed_tier, reasoning_effort=reasoning_effort,
                                         on_usage=lambda usage: queue.record_usage(lease, usage))
        saved = queue.complete(lease, response, source_thread_id=thread_id)
        if not saved:
            raise CodexRunError(f"Batch {lease.batch_id} is no longer assigned to this run")
        return lease.batch_id, thread_id
    finally:
        if not saved:
            queue.release(lease)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queue", type=Path, required=True, help="Path to the SQLite file shared by writers")
    parser.add_argument("--batch-size", type=int, choices=BATCH_SIZES, default=50)
    parser.add_argument("--batches", type=int, default=1, help="Number of batches this worker should submit")
    parser.add_argument("--model", help="Codex model; defaults to the client's selected default")
    args = parser.parse_args()
    if args.batches < 1:
        parser.error("--batches must be at least 1")

    try:
        rules = load_rules()
        queue = ReviewQueue(args.queue, rules)
        with TemporaryDirectory(prefix="review-writer-") as directory:
            schema_path = Path(directory) / "review-schema.json"
            schema_path.write_text(json.dumps(rules.output_schema()), encoding="utf-8")
            for _ in range(args.batches):
                batch_id, thread_id = write_batch(queue, rules, schema_path, args.batch_size, args.model)
                print(f"Batch {batch_id}: stored {args.batch_size} candidates from {thread_id}", flush=True)
    except (ValueError, CodexRunError, OSError, sqlite3.Error) as error:
        print(f"Writer failed: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
