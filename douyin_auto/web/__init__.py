"""本地网页控制台的静态资源与 HTTP 服务。"""

from .server import create_server, serve

__all__ = ["create_server", "serve"]
