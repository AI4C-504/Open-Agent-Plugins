"""Validate the user-selected GitHub destination. No defaults or bundled identities."""
import re
import unicodedata


def repository(value):
    if not isinstance(value, str) or not value.isascii() or value.strip() != value:
        raise ValueError("请提供 GitHub 仓库地址或 owner/repo")
    match = re.fullmatch(
        r"(?:(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/))?"
        r"([a-zA-Z0-9](?:[a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?)/([a-zA-Z0-9._-]{1,104})/?",
        value, re.IGNORECASE)
    if not match:
        raise ValueError("仅接受 GitHub 仓库地址，不含子目录、登录凭据、查询或片段")
    owner, repo = match.groups()
    if repo.lower().endswith(".git"):
        repo = repo[:-4]
    if (not repo or len(repo) > 100 or repo in (".", "..") or ".." in repo
            or repo.endswith(".") or repo.lower().endswith(".git") or "--" in owner):
        raise ValueError("仓库名无效")
    return owner + "/" + repo


def person(value):
    if not isinstance(value, str):
        raise ValueError("请提供姓名")
    name = unicodedata.normalize("NFC", value)
    if (not 1 <= len(name) <= 64 or not name[0].isalnum() or name != name.strip()
            or any(not (c.isalnum() or c in " _-·" or unicodedata.category(c) in ("Mn", "Mc"))
                   for c in name)
            or re.fullmatch(r"CON|PRN|AUX|NUL|(?:COM|LPT)[1-9¹²³]", name, re.I)):
        raise ValueError("姓名必须能作为单个文件夹名，请用文字、数字、内部空格、下划线、中点或连字符")
    return name


def branch_name(value):
    if (not isinstance(value, str) or len(value) > 240 or not re.fullmatch(r"[\w][\w./-]*", value)
            or ".." in value or value == "HEAD" or any(
                not part or part.startswith(".") or part.endswith((".", ".lock"))
                for part in value.split("/"))):
        raise ValueError("无效或不支持的 GitHub 默认分支名")
    return value


def destination(name, repo, repo_id, branch, visibility, allow_public=False):
    name = person(name)
    if visibility not in ("private", "public", "internal"):
        raise ValueError("请先使用 GitHub 插件确认目标仓库的可见范围")
    if visibility != "private" and allow_public is not True:
        raise ValueError("该仓库的日报可能公开或在组织内可见，请在确认可见范围后单独授权")
    if not re.fullmatch("[1-9][0-9]{0,19}", str(repo_id)):
        raise ValueError("请输入 GitHub 返回的仓库 ID")
    return dict(name=name, folder=name, repository=repository(repo), repository_id=str(repo_id),
                branch=branch_name(branch), visibility=visibility, allow_public=visibility != "private")


def from_args(args):
    return destination(args.name, args.repo, args.repo_id, args.branch, args.visibility,
                       getattr(args, "allow_public", False))


def validate(cfg):
    result = destination(cfg["name"], cfg["repository"], cfg["repository_id"],
                         cfg["branch"], cfg["visibility"], cfg.get("allow_public", False))
    if any(cfg.get(k) != v for k, v in result.items() if k != "allow_public"):
        raise ValueError("本地目标配置不一致，请重新确认")
    return result


def fields(cfg):
    return {k: cfg[k] for k in ("name", "repository", "repository_id", "branch", "visibility")}


def verify_remote(cfg, remote):
    """Fail closed on transfers, repo recreation, branch/visibility changes or revoked access."""
    validate(cfg)
    if (remote.get("push") is not True or remote.get("archived") is not False
            or str(remote.get("repository_id")) != cfg["repository_id"]
            or not isinstance(remote.get("repository"), str)
            or remote["repository"].casefold() != cfg["repository"].casefold()
            or remote.get("branch") != cfg["branch"]
            or remote.get("visibility") != cfg["visibility"]):
        raise ValueError("仓库、默认分支、可见范围或权限已变化，未验证目标")
