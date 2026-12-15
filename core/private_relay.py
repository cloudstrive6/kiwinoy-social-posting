"""Client for the private, serialized subscription worker. No ChatGPT auth here."""
import base64, io, json, os, secrets, time, urllib.request, urllib.error, zipfile, zlib
from pathlib import Path

WORKER = "cloudstrive6/subscription-worker"
API = "https://api.github.com/repos/"
PUB = b"""-----BEGIN PUBLIC KEY-----
MIIBojANBgkqhkiG9w0BAQEFAAOCAY8AMIIBigKCAYEAuRwFuSvA/8okLkRv0hcG
LFqog8sTF2XYX21lOLVvdhgVnQ3kV7DjTXYfR6v5zQE7K4vHzB6TXwncDv5y2chM
JDU6X6rnRcjT66HWTvjgE6eo4s2yJirA9HqvLD7eBCryhe2QS89po1g1bl9v5uv4
6onnAYoZ903L5A7eDI95OpLq5pB7t5qS9jmIfKrxqkE4JUsxEtn8I6iipKjXC5Hc
l7s8I5HuE/KFVzlgMQH0tG3jiRgDO1QP0JBCkxl+udzSue46FlOfhNsPrdkfZYBu
9BmoI/p/RC9gbQd6k90egwvmzo5ym2mSyKmqyZs/YZWhLiZDK7fd62+a0ySd6+uW
UOypho7RmdrO99oofcw3+X1ZiZHmE98lHo8cdDwQ+SMIYZVlf1XBQ+fc3XWjSF+b
RwPRBAdoyBxOyOIIe905UwENsBMmqWeotI97s5QUC1RY/8gCo+8YdO9CgBdU/0/x
Z/Op1l70oHAjiT8/isczPLDemBkaXugEkk8SIiYw1zkhAgMBAAE=
-----END PUBLIC KEY-----"""
b64 = lambda b: base64.b64encode(b).decode("ascii")


# Shortest and longest wait for one worker run. The caller's timeout sits in between, so a
# short job is not outlived by a poll (2026-12-15 review: 1500 s outlived 20-minute jobs).
MIN_WAIT, MAX_WAIT = 300, 1500


class RelaySetupError(RuntimeError):
    """A local problem before anything was sent (missing credential, unreadable image,
    oversized input, no attachment transport). Not a sign that the worker is down."""
    setup = True


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def api(repo, path, token, payload=None, download=False):
    req = urllib.request.Request(API + repo + path, data=None if payload is None else json.dumps(payload).encode(),
        headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json", "X-GitHub-Api-Version": "2026-03-10"})
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=45) as res:
            return json.load(res)
    except urllib.error.HTTPError as e:
        if download and e.code == 302 and e.headers["Location"].startswith("https://"):
            with urllib.request.urlopen(e.headers["Location"], timeout=40) as f:
                return f.read(4_000_000)
        raise RuntimeError("Worker transport HTTP " + str(e.code)) from None


def ask(prompt, images=(), search=False, timeout=360):
    try:
        return _ask(prompt, images, search, timeout)
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError("Private worker transport failed: " + type(exc).__name__) from None


def _prepare(prompt, images, search):
    """Encrypt the request locally. Every failure here is a RelaySetupError."""
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        key = secrets.token_bytes(32)
        cipher = AESGCM(key)
        wrapped = serialization.load_pem_public_key(PUB).encrypt(key, padding.OAEP(
            mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=None))
        body = json.dumps({"prompt":prompt,"images":[b64(Path(p).read_bytes()) for p in images],
                           "search":bool(search)}, ensure_ascii=False).encode()
    except Exception as exc:
        raise RelaySetupError("Private worker request could not be prepared: " + type(exc).__name__) from None
    if len(body)>70_000_000:
        raise RelaySetupError("Oversized input. Split the review set.")
    nonce = secrets.token_bytes(12)
    data = b64(nonce + cipher.encrypt(nonce,zlib.compress(body),b"request"))
    return cipher, wrapped, data


def _ask(prompt, images, search, timeout):
    token = os.environ.get("SUBSCRIPTION_DISPATCH_TOKEN", "")
    if not token:
        raise RelaySetupError("Missing private worker dispatch credential")
    cipher, wrapped, data = _prepare(prompt, images, search)
    args = {"wrapped":b64(wrapped)}
    if len(data) < 60000:
        args["payload"] = data
    else:
        repo = os.environ.get("GITHUB_REPOSITORY", "")
        source = os.environ.get("RELAY_SOURCE_TOKEN") or os.environ.get("GH_TOKEN")
        if not source or repo not in ("cloudstrive6/kiwinoy-social-posting","cloudstrive6/the-doomsday-map",
                "cloudstrive6/doomed-doug-studio","cloudstrive6/the-filipino-standard",
                "cloudstrive6/tfs-social-media-and-video-automation"):
            raise RelaySetupError("Missing encrypted attachment transport")
        sha = api(repo,"/git/blobs",source,{"content":data,"encoding":"base64"})["sha"]
        args["pointer"] = repo + ":" + sha
    meta=api(WORKER,"/actions/workflows/ask.yml/dispatches",token,{"ref":"main","inputs":args})
    rid=int(meta["workflow_run_id"])
    end=time.monotonic()+min(MAX_WAIT,max(MIN_WAIT,int(timeout or 0)))
    path="/actions/runs/"+str(rid)
    while time.monotonic() < end:
        time.sleep(9)
        state=api(WORKER,path,token)
        if state["status"]!="completed":
            continue
        if state["conclusion"]!="success":
            raise RuntimeError(f"Private run {rid} did not complete successfully")
        items=api(WORKER,path+"/artifacts",token)["artifacts"]
        artifact=next(a for a in items if a["name"]=="reply" and not a["expired"])
        raw=api(WORKER,"/actions/artifacts/"+str(int(artifact["id"]))+"/zip",token,download=True)
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            if z.getinfo("reply.bin").file_size>2_000_000:
                raise RuntimeError("Oversize worker response")
            value=z.read("reply.bin")
        result=json.loads(cipher.decrypt(value[:12],value[12:],b"reply"))
        if not result["answer"].strip() or (search and not result["searched"]):
            raise RuntimeError("Missing answer or required search evidence")
        return result["answer"].strip()
    try:        # best effort: do not leave the worker running for an answer nobody reads
        api(WORKER,path+"/cancel",token,{})
    except Exception:
        pass
    raise RuntimeError(f"Private worker timeout on {rid}")
