"""Public host allowlist validation against Host Header Injection."""
import os


def _is_trusted_public_host(host: str, fallback_netloc: str = "") -> bool:
    clean = (host or "").strip().lower()
    if not clean:
        return False
    hostname = clean
    if hostname.startswith("["):
        end = hostname.find("]")
        hostname = hostname[1:end] if end != -1 else hostname
    elif ":" in hostname:
        hostname = hostname.rsplit(":", 1)[0]
    allowed_env = [
        item.strip().lower()
        for item in (os.getenv("ALLOWED_PUBLIC_HOSTS") or "").split(",")
        if item.strip()
    ]
    if allowed_env:
        for rule in allowed_env:
            if rule.startswith("."):
                if hostname.endswith(rule) and len(hostname) > len(rule):
                    return True
            elif hostname == rule or clean == rule:
                return True
        return hostname in {"localhost", "127.0.0.1", "::1"}
    if hostname in {"localhost", "127.0.0.1", "::1"} or hostname.endswith(".onrender.com"):
        return True
    if fallback_netloc:
        fb = fallback_netloc.strip().lower()
        fb_host = fb.rsplit(":", 1)[0] if (":" in fb and not fb.startswith("[")) else fb
        if clean == fb or hostname == fb_host:
            return True
    return False
