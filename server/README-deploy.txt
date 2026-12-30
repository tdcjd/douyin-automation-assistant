抖音自动化助手 · 账号中心服务（部署说明）
==========================================
版本：1.0.27 ｜ 端口：8790 ｜ 数据目录：/srv/douyin-accounts
文件：account_server.py（单文件服务，**只用 Python 标准库**）
      account_server_selftest.py（自检）
      README-deploy.txt（本文件）

⚠ 不要动 8787 / 8788 的更新通道（/srv/douyin-update 与 /srv/douyin）：
  账号中心是一个**独立**的服务，只新增 8790 端口和它自己的数据目录。


一、它做什么
------------
· 以服务器为准的账号库：账号 / 昵称 / 等级 / 可逆加密的密码 / 登录痕迹 / 会话；
· 登录发 token，客户端每 10 秒心跳一次；
· 改密码 → pwd_version + 1 → 该账号**所有旧 token 立刻失效**
  （客户端心跳收到 401 password_changed → 停任务 + 弹登录窗）；
· 踢人（kick）→ 该账号所有 token 立刻 401 kicked；
· 开发程序员面板：明文密码、在线状态、最近心跳、设备 / 主机 / IP、登录记录。


二、接口
--------
POST /api/login                {account, password, device_id, host, app_version}
     → 200 {ok, token, user:{account,nickname,level,avatar}, server_time, pwd_version}
     → 401 {ok:false, error:"bad_account"|"bad_password"}
POST /api/heartbeat            {token}
     → 200 {ok:true, server_time, online:true}
     → 401 {ok:false, reason:"password_changed"|"kicked"|"expired"|"unknown"}
POST /api/logout               {token} → {ok:true}
GET  /api/admin/users          ?admin_account=&admin_password=
POST /api/admin/set_password   {admin_account, admin_password, account, password}
POST /api/admin/user           {admin_account, admin_password, action:"add"|"update"|"delete",
                                account, nickname?, level?, password?}
POST /api/admin/kick           {admin_account, admin_password, account}
GET  /api/admin/sessions       ?admin_account=&admin_password=
GET  /api/health               → {ok:true, version, users:N, server_time}

鉴权：admin 接口要求 admin_account 的 level == developer **且密码正确**，否则 403；
      也可以把凭据放在请求头 X-Admin-Account / X-Admin-Password 里。
限速：每个 IP 每分钟 —— login 20 次、admin 120 次、heartbeat 180 次，超出 429。


三、部署（已经在 127.0.0.1 上做过一次，这里是复现步骤）
------------------------------------------------------------
1) 传文件（在开发机的项目根目录）：

   python tools\\deploy_account_server.py            # 用 tools\\publish_update.py 里的 SSH 凭据
                                                     # （凭据不写在本目录，也不打印）

2) 服务器上：

   mkdir -p /srv/douyin-accounts
   cp /root/douyin-account/account_server.py        /srv/douyin-accounts/
   cp /root/douyin-account/account_server_selftest.py /srv/douyin-accounts/
   cd /srv/douyin-accounts && python3 account_server_selftest.py     # 55 项自检

   # systemd 常驻（推荐）
   cat > /etc/systemd/system/douyin-account.service <<'EOF'
   [Unit]
   Description=Douyin Auto account center (:8790)
   After=network.target

   [Service]
   Type=simple
   WorkingDirectory=/srv/douyin-accounts
   ExecStart=/usr/bin/python3 /srv/douyin-accounts/account_server.py --port 8790 --data-dir /srv/douyin-accounts
   Restart=always
   RestartSec=3
   StandardOutput=append:/srv/douyin-accounts/service.out
   StandardError=append:/srv/douyin-accounts/service.err

   [Install]
   WantedBy=multi-user.target
   EOF
   systemctl daemon-reload
   systemctl enable --now douyin-account.service
   systemctl status douyin-account.service --no-pager

   # 没有 systemd 权限时的兜底（nohup + PID 文件 + rc.local 开机自启）
   cd /srv/douyin-accounts && nohup python3 account_server.py --port 8790 \
       >> /srv/douyin-accounts/nohup.log 2>&1 & echo $! > /srv/douyin-accounts/account_server.pid
   # /etc/rc.local（在 exit 0 之前）追加：
   #   ( cd /srv/douyin-accounts && nohup python3 account_server.py --port 8790 >> nohup.log 2>&1 & )

3) 验证（在**公网**另一台机器上）：

   curl -s -m 8 http://127.0.0.1:8790/api/health
   → {"ok": true, "version": "1.0.27", "users": 5, ...}


四、数据文件（都在 /srv/douyin-accounts/ 下）
----------------------------------------------
users.json    账号库（含 pwd_enc 可逆密文、sessions 会话、meta.pwd_version_map）
users.json.bak 每次保存前的自动备份
users_key.txt 可逆加密的固定盐（删了也能用内置盐，**密码不会因此失效**）
server.log    运行日志（滚动到 server.log.1，5 MB 一滚；**不写明文密码**）
service.out / service.err   systemd 的 stdout/stderr


五、排错
--------
· 端口被占：ss -lntp | grep 8790     → 换 --port 或 kill 旧进程
· 公网访问不了：① ss -lntp 确认在听 0.0.0.0:8790；② 腾讯云安全组放行 8790；
  ③ iptables -S | grep 8790
· 看服务状态：systemctl status douyin-account --no-pager -l
· 看日志：tail -f /srv/douyin-accounts/server.log
· 手动跑一遍自检：cd /srv/douyin-accounts && python3 account_server_selftest.py
