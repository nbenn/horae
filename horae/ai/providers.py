"""Language model backends for the AI step, tried in order:

  1. synthetic.new (OpenAI-compatible); key from the secret named by
     `synthetic_secret`, model `synthetic_model` (or HORAE_AI_MODEL)
  2. Anthropic API; key from the secret named by `anthropic_secret`
  3. the `claude` CLI in print mode (uses the CLI's own login)

Options under `[ai]` in horae.toml.
"""

import json
import os
import re
import subprocess
import urllib.error
import urllib.request

from .. import secrets
from ..config import settings

DEFAULTS = dict(
    synthetic_secret="synthetic-api-key",
    synthetic_url="https://api.synthetic.new/openai/v1/chat/completions",
    synthetic_model="syn:large:text",
    anthropic_secret="anthropic-api-key",
    model="claude-opus-5-5",
)


def opt(key):
    if key == "synthetic_model" and os.environ.get("HORAE_AI_MODEL"):
        return os.environ["HORAE_AI_MODEL"]
    return settings().get("ai", {}).get(key, DEFAULTS[key])


def parse_result(text, schema):
    """Validate model output, tolerating a ```json fence around it."""
    m = re.search(r"\{.*\}", text, re.S)
    return schema.model_validate_json(m.group(0) if m else text)


def call_synthetic(key, system, user, schema):
    js = schema.model_json_schema()
    messages = [
        {"role": "system", "content": system + "\nAnswer with a single JSON object "
         "matching this schema, nothing else:\n" + json.dumps(js)},
        {"role": "user", "content": user},
    ]

    def post(response_format):
        body = dict(model=opt("synthetic_model"), messages=messages, max_tokens=32000,
                    response_format=response_format)
        req = urllib.request.Request(
            opt("synthetic_url"), data=json.dumps(body).encode(), method="POST",
            headers={"Authorization": f"Bearer {key}",
                     "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=900) as r:
            return json.load(r)["choices"][0]["message"]["content"]

    try:
        text = post({"type": "json_schema", "json_schema": {
            "name": "assignments", "schema": js, "strict": True}})
    except urllib.error.HTTPError as e:
        if e.code != 400:
            raise RuntimeError(f"synthetic: {e.code} {e.read().decode()[:300]}") from e
        text = post({"type": "json_object"})  # model without schema support
    try:
        return parse_result(text, schema)
    except ValueError:
        # one retry with the validation problem spelled out
        messages.append({"role": "assistant", "content": text})
        messages.append({"role": "user", "content": "That was not valid JSON for the "
                         "schema. Reply with the corrected JSON object only."})
        return parse_result(post({"type": "json_object"}), schema)


def call_api(key, system, user, schema):
    import anthropic
    client = anthropic.Anthropic(api_key=key)
    response = client.messages.parse(
        model=opt("model"),
        max_tokens=16000,
        system=system,
        output_config={"effort": "medium"},
        messages=[{"role": "user", "content": user}],
        output_format=schema,
    )
    if response.stop_reason == "refusal":
        raise RuntimeError("model refused the request")
    return response.parsed_output


def call_cli(system, user, schema):
    cmd = ["claude", "-p", "--tools", "", "--strict-mcp-config",
           "--no-session-persistence", "--output-format", "json",
           "--model", opt("model"), "--system-prompt", system,
           "--json-schema", json.dumps(schema.model_json_schema())]
    res = subprocess.run(cmd, input=user, capture_output=True, text=True, timeout=900)
    try:
        out = json.loads(res.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"claude CLI failed: {res.stderr or res.stdout}"[:500]) from None
    if out.get("is_error"):
        raise RuntimeError(f"claude CLI: {out.get('result')}")
    return schema.model_validate(out["structured_output"])


def complete(system, user, schema):
    """The model's answer to `user`, validated against the pydantic `schema`."""
    if key := secrets.get(opt("synthetic_secret")):
        return call_synthetic(key, system, user, schema)
    if key := secrets.get(opt("anthropic_secret")):
        return call_api(key, system, user, schema)
    return call_cli(system, user, schema)
