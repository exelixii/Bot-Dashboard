"""Firebase email/password publisher. No admin keys, bot credentials or phone login required."""
import argparse
import base64
import http.client
import json
import os
from pathlib import Path
import secrets
import subprocess
import time
import urllib.parse


CONFIG = json.loads(Path(__file__).with_name("firebase-config.json").read_text(encoding="utf-8"))
HOST = "bot-dashboard-20495-default-rtdb.firebaseio.com"
if CONFIG["databaseURL"] != "https://" + HOST:
    raise ValueError("Unexpected database URL")


def credentials_path():
    return Path(os.environ["LOCALAPPDATA"]) / "BotDashboard" / (CONFIG["projectId"] + ".dpapi")


def windows_protect(blob, *, decrypt=False):
    # Windows DPAPI with CurrentUser scope. Keep secrets out of process arguments and logs.
    method = "Unprotect" if decrypt else "Protect"
    command = f"""
    $ErrorActionPreference = 'Stop'
    Add-Type -AssemblyName System.Security
    $bytes = [Convert]::FromBase64String([Console]::In.ReadToEnd())
    $out = [Security.Cryptography.ProtectedData]::{method}(
        $bytes, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser)
    [Console]::Write([Convert]::ToBase64String($out))
    """
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                            input=base64.b64encode(blob), capture_output=True, timeout=20,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode or not result.stdout:
        raise RuntimeError("Windows cannot access the publisher credentials under this login")
    return base64.b64decode(result.stdout, validate=True)


def authenticate(register=False):
    path = credentials_path()
    if register:
        path.parent.mkdir(parents=True, exist_ok=True)
        account = {"email": f"publisher-{secrets.token_hex(8)}@bot-dashboard-20495.invalid",
                   "password": secrets.token_urlsafe(40) + "aA2!"}
        encrypted = windows_protect(json.dumps(account).encode())
        # Save before registration, so a lost response can be recovered via sign-in.
        with path.open("xb") as out:
            out.write(encrypted)
    credentials = json.loads(windows_protect(path.read_bytes(), decrypt=True))
    action = "signUp" if register else "signInWithPassword"
    conn = http.client.HTTPSConnection("identitytoolkit.googleapis.com", timeout=15)
    try:
        conn.request("POST", f"/v1/accounts:{action}?key={CONFIG['apiKey']}",
                     json.dumps(dict(credentials, returnSecureToken=True)),
                     {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"Firebase {action} failed (HTTP {response.status})")
        return json.load(response)
    finally:
        conn.close()


class Publisher:
    def __init__(self):
        self.connection = http.client.HTTPSConnection(HOST, timeout=12)
        self.expires = 0
        self.sent = {}

    def publish(self, payload, passphrase):
        from dashboard_collector import encrypt_payload
        if not passphrase:
            raise ValueError("Firebase publishing requires a dashboard passphrase")
        if time.monotonic() >= self.expires:
            auth = authenticate()
            self.token = auth["idToken"]
            self.expires = time.monotonic() + int(auth["expiresIn"]) - 300

        # Compare before encryption. A new random IV would otherwise change every byte.
        state = {k: v for k, v in payload.items() if k not in ("generated", "accountsChecked", "history")}
        parts = {"state": state, "history": payload["history"]}
        update = {"generated": payload["generated"],
                  "accountsChecked": payload.get("accountsChecked", payload["generated"])}
        for key, value in parts.items():
            if self.sent.get(key) != value:
                update[key] = encrypt_payload(value, passphrase)

        query = urllib.parse.urlencode({"auth": self.token, "print": "silent"})
        try:
            self.connection.request("PATCH", "/dashboard.json?" + query,
                                    json.dumps(update, separators=(",", ":")),
                                    {"Content-Type": "application/json"})
            response = self.connection.getresponse()
            response.read()
            if response.status in (401, 403):
                self.expires = 0
            if response.status != 204:
                raise RuntimeError(f"Firebase write failed (HTTP {response.status})")
        except Exception:
            self.sent.clear()  # the server may have applied a request before the timeout
            self.connection.close()
            raise
        self.sent = parts


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--register", action="store_true", help="Create the PC account once")
    args = parser.parse_args()
    print("Publisher UID:", authenticate(args.register)["localId"])
