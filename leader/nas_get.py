#!/usr/bin/env python3
"""Download a file from your NAS via SFTP over the Tailscale proxy.
Usage: nas_get.py <remote_path> <local_path>

配置（改成你自己的）：
  NAS_HOST：你 NAS 的 tailnet 地址（例如 100.90.x.x）
  NAS_USER：NAS 上有权限读交货目录的 SSH 用户名
  SSH key：领队 VM 上 ~/.ssh/id_ed25519（部署时已配好密钥登录）
Same key/user/proxy as nas_put.py.
"""
import base64, hashlib, os, socket, sys, urllib.parse
import paramiko

def proxied_sock(addr, port):
    proxy = urllib.parse.urlparse(os.environ["HTTPS_PROXY"])
    auth = ""
    if proxy.username:
        cred = base64.b64encode(f"{proxy.username}:{proxy.password}".encode()).decode()
        auth = f"Proxy-Authorization: Basic {cred}\r\n"
    s = socket.create_connection((proxy.hostname, 3130), timeout=20)
    s.sendall(f"CONNECT {addr}:{port} HTTP/1.1\r\nHost: {addr}:{port}\r\n{auth}\r\n".encode())
    buf = b""
    s.settimeout(60)
    while b"\r\n\r\n" not in buf:
        chunk = s.recv(1024)
        if not chunk:
            break
        buf += chunk
    if b"200" not in buf.split(b"\r\n")[0]:
        raise RuntimeError(f"proxy CONNECT failed: {buf[:100]!r}")
    return s

NAS_HOST = "__YOUR_NAS_TAILNET__"  # 改成你 NAS 的 tailnet 地址
NAS_USER = "__YOUR_NAS_SSH_USER__"  # 改成 NAS 的 SSH 用户名

remote, local = sys.argv[1], sys.argv[2]
client = paramiko.SSHClient()
client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
client.connect(NAS_HOST, port=22, username=NAS_USER,
    key_filename=os.path.expanduser("~/.ssh/id_ed25519"),
    sock=proxied_sock(NAS_HOST, 22), timeout=20,
    allow_agent=False, look_for_keys=False)
sftp = client.open_sftp()
sftp.get(remote, local)
st = sftp.stat(remote)
data = open(local, "rb").read()
print(f"downloaded {remote} -> {local} ({st.st_size} bytes, sha256 {hashlib.sha256(data).hexdigest()})")
sftp.close()
client.close()
