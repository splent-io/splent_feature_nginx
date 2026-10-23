from splent_framework.blueprints.base_blueprint import create_blueprint

nginx_bp = create_blueprint(__name__)


def init_feature(app):
    _register_menu(app)


def _register_menu(app):
    """The site through the proxy, in the Administration section, for
    administrators.

    The proxy is another container, so the entry is an address and not an
    endpoint: the server name and the host port inject_config read, as
    nginx answers them. It opens in a new tab, as the hook's link does, so
    the administrator keeps the application. An address has no screen
    whose roles it could take, and every signed-in account would see it,
    so it names its role: it is a tool to check the proxy, not a page of
    the site. The layout.authenticated_sidebar hook in hooks.py draws its
    link for the shells that still render slots; it stays for one minor,
    and a shell draws one or the other, never both.
    """
    from splent_framework.nav.menu_registry import register_menu_item

    host = _host(app.config.get("NGINX_SERVER_NAME", "localhost"))
    port = str(app.config.get("NGINX_HTTP_HOST_PORT", "80"))
    register_menu_item(
        "nginx",
        "Nginx",
        href=f"http://{host}" if port == "80" else f"http://{host}:{port}",
        icon="globe",
        section="admin",
        order=90,
        roles="admin",
        external=True,
    )


def _host(server_name):
    """The host a browser can open for an nginx server_name.

    server_name may list several names, and a name may be a wildcard
    (*.example.org), a regular expression (~^www\\d+) or the catch-all _,
    none of which is a host. The first name that is one is taken, without
    the leading dot of .example.org, and localhost when there is none.
    """
    for name in (server_name or "").split():
        name = name.lstrip(".")
        if name and name != "_" and "*" not in name and not name.startswith("~"):
            return name
    return "localhost"


def inject_context_vars(app):
    return {}
