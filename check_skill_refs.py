#!/usr/bin/env python3
"""
スキル（SKILL.md など）が参照しているパッケージ名・GitHubリポジトリが
今も存在するかを調べる読み取り専用のチェッカー。

使い方:
    python3 check_skill_refs.py                 # ~/.claude/skills と ./.claude/skills を調べる
    python3 check_skill_refs.py path/to/skills  # フォルダやファイルを指定
    GITHUB_TOKEN=ghp_xxx python3 check_skill_refs.py   # GitHubの回数制限(1時間60回)を緩める

やること: ファイルを読み、npm / PyPI / GitHub に GET で問い合わせるだけ。
何もインストール・実行・書き換えしない。
"""
import json
import os
import re
import shlex
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

TEXT_EXT = {".md", ".txt", ".sh", ".bash", ".zsh", ".py", ".js", ".mjs", ".ts",
            ".json", ".yaml", ".yml", ".toml"}
RECENT_DAYS = 180  # これより新しく作られた名前は「最近だれかが取った」可能性として注意を出す

NPM_RE = re.compile(r"^(@[a-z0-9~-][a-z0-9._~-]*/)?[a-z0-9~-][a-z0-9._~-]*$")
PY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
GH_RE = re.compile(r"github\.com[/:]([A-Za-z0-9-]+)/([A-Za-z0-9._-]+)")
GH_SKIP_OWNERS = {"orgs", "settings", "features", "topics", "marketplace", "apps",
                  "sponsors", "about", "login", "search", "collections"}

NPM_VALUE_FLAGS = {"-p", "--package", "--registry", "--prefix", "-w", "--workspace", "-c", "--call"}
PIP_VALUE_FLAGS = {"-r", "--requirement", "-c", "--constraint", "-e", "--editable", "-i",
                   "--index-url", "--extra-index-url", "-t", "--target", "--python", "--from", "--with"}

# (コマンドの正規表現, 種類, 最初のパッケージだけ取るか)
COMMANDS = [
    (re.compile(r"\bnpx\s+(.*)"), "npm", True),
    (re.compile(r"\b(?:bunx|pnpm\s+dlx|yarn\s+dlx)\s+(.*)"), "npm", True),
    (re.compile(r"\bnpm\s+(?:install|i|add)\s+(.*)"), "npm", False),
    (re.compile(r"\b(?:pnpm|yarn|bun)\s+add\s+(.*)"), "npm", False),
    (re.compile(r"\buvx\s+(.*)"), "pypi", True),
    (re.compile(r"\bpipx\s+(?:install|run)\s+(.*)"), "pypi", True),
    (re.compile(r"\b(?:uv\s+)?pip3?\s+install\s+(.*)"), "pypi", False),
    (re.compile(r"\buv\s+add\s+(.*)"), "pypi", False),
]


def tokens_of(rest):
    rest = re.split(r"&&|\|\||[|;`]|\)", rest)[0]
    try:
        return shlex.split(rest, comments=True)
    except ValueError:
        return rest.split()


def clean_npm(tok):
    if tok.startswith("@"):
        at = tok.find("@", 1)
        return tok if at == -1 else tok[:at]
    return tok.split("@", 1)[0]


def clean_py(tok):
    tok = re.split(r"[\[<>=!~;@ ]", tok, maxsplit=1)[0]
    return tok


def extract(line):
    found = []
    for rx, kind, first_only in COMMANDS:
        m = rx.search(line)
        if not m:
            continue
        toks = tokens_of(m.group(1))
        skip_next = False
        for t in toks:
            if skip_next:
                skip_next = False
                continue
            flags = NPM_VALUE_FLAGS if kind == "npm" else PIP_VALUE_FLAGS
            if t in flags:
                skip_next = True
                continue
            if t.startswith("-"):
                continue
            if t.startswith("<") or any(c in t for c in "$`{}*") or t.startswith((".", "/", "~", "http", "git+")):
                if first_only:
                    break
                continue
            name = clean_npm(t) if kind == "npm" else clean_py(t)
            ok = NPM_RE.match(name.lower()) if kind == "npm" else PY_RE.match(name)
            if ok and not name.endswith((".txt", ".toml", ".cfg", ".whl", ".tgz")):
                found.append((kind, name))
            if first_only:
                break
    for owner, repo in GH_RE.findall(line):
        repo = re.sub(r"\.git$", "", repo).rstrip(".")
        if owner.lower() not in GH_SKIP_OWNERS and repo:
            found.append(("github", f"{owner}/{repo}"))
    return found


def get_json(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": "skill-ref-checker", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, None
    except Exception as e:  # ネットワークエラーなど
        return None, str(e)


def age_note(iso):
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return ""
    days = (datetime.now(timezone.utc) - dt).days
    note = f"作成 {dt.date()}"
    if days <= RECENT_DAYS:
        note += f"（{days}日前に作られた新しい名前。本物か確認を）"
    return note


def check_npm(name):
    st, data = get_json("https://registry.npmjs.org/" + urllib.parse.quote(name, safe="@"))
    if st == 404:
        if name.startswith("@"):
            return "MISSING", "npmに存在しない（スコープの持ち主しか登録できないので危険度はやや低い）"
        return "DANGER", "npmに存在しない → 誰でも登録できる"
    if st != 200 or not isinstance(data, dict):
        return "ERROR", f"確認できず（{st} {data if st is None else ''}）"
    t = data.get("time", {})
    if "unpublished" in t or not data.get("versions"):
        return "DANGER", "npmで削除（unpublish）済み"
    return ("WARN" if "日前" in age_note(t.get("created")) else "OK"), age_note(t.get("created"))


def check_pypi(name):
    st, data = get_json(f"https://pypi.org/pypi/{urllib.parse.quote(name)}/json")
    if st == 404:
        return "DANGER", "PyPIに存在しない → 誰でも登録できる"
    if st != 200 or not isinstance(data, dict):
        return "ERROR", f"確認できず（{st} {data if st is None else ''}）"
    times = [f["upload_time_iso_8601"] for files in data.get("releases", {}).values()
             for f in files if f.get("upload_time_iso_8601")]
    note = age_note(min(times)) if times else ""
    return ("WARN" if "日前" in note else "OK"), note


def check_github(full):
    headers = {"Accept": "application/vnd.github+json"}
    if os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
    owner = full.split("/")[0]
    st, data = get_json(f"https://api.github.com/repos/{full}", headers)
    if st == 200 and isinstance(data, dict):
        real = data.get("full_name", full)
        if real.lower() != full.lower():
            return "WARN", f"{real} に名前が変わっている → 旧名は再登録されうる。参照を新しい名前に直す"
        return "OK", ""
    if st in (403, 429):
        return "ERROR", "GitHubの回数制限。GITHUB_TOKEN を設定して再実行"
    if st == 404:
        st2, _ = get_json(f"https://api.github.com/users/{owner}", headers)
        if st2 == 404:
            return "DANGER", f"アカウント {owner} ごと消えている → だれでも同じ名前で作り直せる"
        return "MISSING", "リポジトリがない（削除・非公開・名前の誤り）。持ち主は存在する"
    return "ERROR", f"確認できず（{st}）"


CHECKERS = {"npm": check_npm, "pypi": check_pypi, "github": check_github}
LABEL = {"DANGER": "🚨 危険", "MISSING": "⚠️ 見つからない", "WARN": "🔎 要確認",
         "ERROR": "❔ 確認できず", "OK": "✅ OK"}


def iter_files(paths):
    for p in paths:
        p = os.path.expanduser(p)
        if os.path.isfile(p):
            yield p
        elif os.path.isdir(p):
            for root, dirs, files in os.walk(p):
                dirs[:] = [d for d in dirs if d not in {".git", "node_modules", ".venv", "__pycache__"}]
                for f in files:
                    if os.path.splitext(f)[1].lower() in TEXT_EXT or f == "SKILL.md":
                        yield os.path.join(root, f)


def main():
    paths = sys.argv[1:] or ["~/.claude/skills", "./.claude/skills"]
    refs = {}  # (kind, name) -> [場所]
    nfiles = 0
    for f in iter_files(paths):
        nfiles += 1
        try:
            with open(f, encoding="utf-8", errors="ignore") as fh:
                for i, line in enumerate(fh, 1):
                    for key in extract(line):
                        refs.setdefault(key, []).append(f"{f}:{i}")
        except OSError:
            continue
    home = os.path.expanduser("~")
    print(f"調べたファイル: {nfiles}  見つかった参照: {len(refs)}\n")
    if not refs:
        print("パッケージやGitHubへの参照は見つかりませんでした。")
        return 0
    order = {"DANGER": 0, "MISSING": 1, "WARN": 2, "ERROR": 3, "OK": 4}
    results = []
    for (kind, name), where in refs.items():
        status, note = CHECKERS[kind](name)
        results.append((order[status], status, kind, name, note, where))
    results.sort()
    for _, status, kind, name, note, where in results:
        print(f"{LABEL[status]:<10} [{kind}] {name}  {note}")
        for w in where[:3]:
            print(f"      └ {w.replace(home, '~')}")
        if len(where) > 3:
            print(f"      └ ほか {len(where) - 3} か所")
    counts = {s: sum(1 for r in results if r[1] == s) for s in order}
    print("\n集計: " + " / ".join(f"{LABEL[s]} {counts[s]}" for s in order))
    return 1 if counts["DANGER"] else 0


if __name__ == "__main__":
    sys.exit(main())
