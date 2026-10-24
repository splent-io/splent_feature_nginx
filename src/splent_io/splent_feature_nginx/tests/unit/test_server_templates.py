"""The server templates, rendered as the nginx image renders them, and read.

The image runs envsubst over docker/nginx/templates on every start, with
the variables its compose file passes, and nginx then reads the result.
Nothing here runs nginx: the rendered text is parsed into its directives,
and the parts that decide what a request gets are evaluated the way nginx
evaluates them. Which location answers a path (exact, then the longest
prefix, then the first regex that matches), which server answers a Host,
and what a map chain turns a value into. That is enough to check what
each template promises:

* the app is resolved per request through Docker's DNS, so nginx starts
  while the web container does not exist yet and follows it when it is
  recreated;
* a Host the server is not named for never reaches the app, and one of the
  site's other names is redirected to the canonical one;
* only the requests that publish to Zenodo or build a ZIP get the long
  timeout;
* the account forms are rate limited per client address;
* the access log carries a request id and no token, in the path, in the
  query or in the Referer;
* the trusted proxies name the client and nobody else does.

Both templates are checked alike, since a rule production depends on has
to be exercised in development first.
"""

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

FEATURE = Path(__file__).resolve().parents[5]
DOCKER = FEATURE / "docker"
TEMPLATES = DOCKER / "nginx" / "templates"
TRUSTED_PROXIES_SCRIPT = (
    DOCKER / "nginx" / "docker-entrypoint.d" / "15-splent-trusted-proxies.sh"
)
REDIRECTS_SCRIPT = DOCKER / "nginx" / "docker-entrypoint.d" / "16-splent-redirects.sh"

if not TEMPLATES.is_dir():  # an installed copy ships no docker/ directory
    pytest.skip("the feature's docker/ directory is not here", allow_module_level=True)

ENVIRONMENTS = ("dev", "prod")
SERVER_NAME = "hub.example.org www.hub.example.org"
UPSTREAM = "hub_web:5000"
LONG_TIMEOUT = "600s"
SHORT_TIMEOUT = "120s"


# ── Rendering, as the image's 20-envsubst-on-templates.sh does ──────────────


def compose_environment(env):
    """The variables docker-compose.<env>.yml passes, with the values a
    product gets by default: the compose default, else the .env example's.
    """
    text = (DOCKER / f"docker-compose.{env}.yml").read_text(encoding="utf-8")
    example = env_example(env)
    values = {}
    for name, default in re.findall(
        r"^\s*-\s*([A-Z][A-Z0-9_]*)=\$\{[A-Z0-9_]+(?::-([^}]*))?\}", text, re.M
    ):
        values[name] = default if default else example.get(name, "")
    values.update(
        NGINX_SERVER_NAME=SERVER_NAME,
        NGINX_UPSTREAM_HOST=UPSTREAM.split(":")[0],
        NGINX_UPSTREAM_PORT=UPSTREAM.split(":")[1],
    )
    return values


def env_example(env):
    path = DOCKER / (".env.prod.example" if env == "prod" else ".env.example")
    values = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            name, value = line.split("=", 1)
            values[name.strip()] = value.strip()
    return values


def template_text(env):
    return (TEMPLATES / f"default.{env}.conf.template").read_text(encoding="utf-8")


def render(text, env_values):
    """envsubst with the variable list: ${NAME} and $NAME, for listed names."""

    def replace(match):
        name = match.group(1) or match.group(2)
        return env_values[name] if name in env_values else match.group(0)

    return re.sub(r"\$\{([A-Za-z_]\w*)\}|\$([A-Za-z_]\w*)", replace, text)


# ── Parsing, as nginx tokenises a configuration file ────────────────────────


@dataclass
class Directive:
    name: str
    args: list
    block: list | None = None

    def all(self, name):
        return [d for d in self.block or [] if d.name == name]

    def one(self, name):
        found = self.all(name)
        assert len(found) == 1, f"{len(found)} {name} directives in {self.name}"
        return found[0]


TOKEN = re.compile(
    r"""(?P<space>\s+)
      | (?P<comment>\#[^\n]*)
      | "(?P<dq>(?:[^"\\]|\\.)*)"
      | '(?P<sq>(?:[^'\\]|\\.)*)'
      | (?P<punct>[{};])
      | (?P<word>(?:[^\s{};"'\\]|\\.)+)""",
    re.X | re.S,
)


def _unquote(text):
    """nginx drops the backslash before a quote or a backslash, turns \\t,
    \\r and \\n into the characters, and keeps every other backslash."""
    out, i = [], 0
    while i < len(text):
        if text[i] == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            if nxt in "\"'\\":
                out.append(nxt)
                i += 2
                continue
            if nxt in "trn":
                out.append({"t": "\t", "r": "\r", "n": "\n"}[nxt])
                i += 2
                continue
        out.append(text[i])
        i += 1
    return "".join(out)


def tokens(text):
    pos = 0
    while pos < len(text):
        match = TOKEN.match(text, pos)
        assert match, f"cannot read the configuration at {text[pos : pos + 40]!r}"
        pos = match.end()
        kind = match.lastgroup
        if kind in ("space", "comment"):
            continue
        if kind in ("dq", "sq"):
            yield ("word", _unquote(match.group(kind)))
        else:
            yield (kind, match.group(kind))


def parse(text):
    stream = list(tokens(text))
    position = 0

    def block():
        nonlocal position
        directives = []
        words = []
        while position < len(stream):
            kind, value = stream[position]
            position += 1
            if kind == "word":
                words.append(value)
            elif value == ";":
                assert words, "an empty directive"
                directives.append(Directive(words[0], words[1:]))
                words = []
            elif value == "{":
                assert words, "a block without a directive"
                directives.append(Directive(words[0], words[1:], block()))
                words = []
            else:  # "}"
                assert not words, f"unterminated directive {words}"
                return directives
        assert not words, f"unterminated directive {words}"
        return directives

    http = Directive("http", [], block())
    assert position == len(stream), "unbalanced braces"
    return http


@pytest.fixture(params=ENVIRONMENTS)
def env(request):
    return request.param


@pytest.fixture
def http(env):
    return parse(render(template_text(env), compose_environment(env)))


def servers(http):
    return http.all("server")


def default_server(http):
    (server,) = [s for s in servers(http) if "default_server" in s.one("listen").args]
    return server


def site_server(http):
    (server,) = [
        s for s in servers(http) if s.one("server_name").args == SERVER_NAME.split()
    ]
    return server


def health_server(http):
    (server,) = [
        s for s in servers(http) if s.one("server_name").args == ["splent-healthcheck"]
    ]
    return server


def server_for(http, host):
    """The server nginx picks for a Host on port 80: the one named for it,
    else the default_server."""
    for server in servers(http):
        if host in server.one("server_name").args:
            return server
    return default_server(http)


def location_for(server, path):
    """The location nginx picks for PATH: an exact match, else the longest
    prefix if it says ^~, else the first regex that matches, else the
    longest prefix."""
    locations = server.all("location")
    for location in locations:
        if location.args[0] == "=" and location.args[1] == path:
            return location
    prefixes = [
        (location.args[-1], location)
        for location in locations
        if location.args[0] not in ("=", "~", "~*")
        and path.startswith(location.args[-1])
    ]
    longest = max(prefixes, key=lambda item: len(item[0]))[1] if prefixes else None
    if longest is not None and longest.args[0] == "^~":
        return longest
    for location in locations:
        if location.args[0] in ("~", "~*"):
            flags = re.I if location.args[0] == "~*" else 0
            if re.search(location.args[1], path, flags):
                return location
    return longest


def effective(server, location, name):
    """A directive's arguments in LOCATION, inherited from SERVER when the
    location does not set it."""
    for scope in (location, server):
        found = scope.all(name)
        if found:
            return found[-1].args
    return None


# ── Variables, as nginx evaluates maps ──────────────────────────────────────

VARIABLE = re.compile(r"\$(?:\{(\w+)\}|(\d)|([A-Za-z_]\w*))")


class Variables:
    """Evaluate nginx variables: the request's own, then the maps."""

    def __init__(self, http, request):
        self.request = dict(request)
        self.maps = {}
        for directive in http.all("map"):
            source, output = directive.args
            self.maps[output.lstrip("$")] = (source, directive.block)

    def __getitem__(self, name):
        if name in self.request:
            return self.request[name]
        if name not in self.maps:
            return f"<{name}>"
        source, entries = self.maps[name]
        value = self.expand(source)
        default = ""
        for entry in entries:
            if entry.name == "default":
                default = entry.args[0]
            elif not entry.name.startswith("~") and entry.name == value:
                return self.expand(entry.args[0])
        for entry in entries:
            if entry.name.startswith("~"):
                pattern, flags = entry.name[1:], 0
                if pattern.startswith("*"):
                    pattern, flags = pattern[1:], re.I
                match = re.search(pattern, value, flags)
                if match:
                    return self.expand(entry.args[0], match)
        return self.expand(default)

    def expand(self, text, match=None):
        def replace(found):
            named, capture, plain = found.groups()
            if capture:
                return (match.group(int(capture)) or "") if match else ""
            return self[named or plain]

        return VARIABLE.sub(replace, text)


def log_line(http, **request):
    request.setdefault("request_method", "GET")
    request.setdefault("server_protocol", "HTTP/1.1")
    request.setdefault("args", "")
    request.setdefault("http_referer", "")
    request.setdefault("http_x_request_id", "")
    request.setdefault("request_id", "0123456789abcdef0123456789abcdef")
    request.setdefault("from_trusted_proxy", "0")
    (log_format,) = [d for d in http.all("log_format") if d.args[0] == "splent"]
    return Variables(http, request).expand("".join(log_format.args[1:]))


# ── Wiring: compose, image and templates agree ──────────────────────────────


def test_each_environment_loads_its_own_template():
    dev = (DOCKER / "docker-compose.dev.yml").read_text(encoding="utf-8")
    image = (DOCKER / "Dockerfile.prod").read_text(encoding="utf-8")

    assert "templates/default.dev.conf.template:/etc/nginx/templates/" in dev
    assert "COPY nginx/templates/default.prod.conf.template /etc/nginx/templates/" in (
        image
    )


def test_the_compose_file_passes_every_variable_the_template_reads(env):
    read = set(re.findall(r"\$\{([A-Za-z_]\w*)\}", template_text(env)))

    assert read <= set(compose_environment(env))


def test_nothing_is_left_to_substitute(env):
    rendered = render(template_text(env), compose_environment(env))

    assert not re.findall(r"\$\{[A-Za-z_]\w*\}", rendered)


def test_every_variable_the_compose_file_needs_has_a_value(env):
    compose = (DOCKER / f"docker-compose.{env}.yml").read_text(encoding="utf-8")
    needed = set(re.findall(r"\$\{([A-Z][A-Z0-9_]*)\}", compose))

    assert needed <= set(env_example(env))


def test_production_asks_for_the_server_name():
    assert env_example("prod")["NGINX_SERVER_NAME"] == "<SET>"


@pytest.mark.parametrize(
    "cidrs, trusted, realip",
    [
        ("", "", ""),
        (
            "172.16.0.0/12, 127.0.0.1/32",
            "172.16.0.0/12 1;\n127.0.0.1/32 1;\n",
            "set_real_ip_from 172.16.0.0/12;\nset_real_ip_from 127.0.0.1/32;\n",
        ),
    ],
    ids=["nobody", "two ranges"],
)
def test_the_entrypoint_writes_both_trust_files(tmp_path, cidrs, trusted, realip):
    if shutil.which("sh") is None:
        pytest.skip("no sh to run the entrypoint script with")
    environment = dict(
        os.environ,
        NGINX_TRUSTED_PROXY_CIDRS=cidrs,
        SPLENT_TRUSTED_PROXIES_DIR=str(tmp_path),
    )

    subprocess.run(
        ["sh", str(TRUSTED_PROXIES_SCRIPT)],
        env=environment,
        check=True,
        capture_output=True,
    )

    assert (tmp_path / "trusted.conf").read_text() == trusted
    assert (tmp_path / "realip.conf").read_text() == realip


def test_the_image_bakes_both_trust_files_empty():
    image = (DOCKER / "Dockerfile.prod").read_text(encoding="utf-8")

    assert "/etc/nginx/trusted_proxies/trusted.conf" in image
    assert "/etc/nginx/trusted_proxies/realip.conf" in image


# ── Upstream resolution ─────────────────────────────────────────────────────


def test_there_is_no_static_upstream(http):
    assert not http.all("upstream")


def test_the_app_is_resolved_per_request_through_docker_dns(http):
    server = site_server(http)
    resolver = server.one("resolver").args

    assert resolver[0] == "127.0.0.11"
    assert "valid=10s" in resolver
    assert server.one("set").args == ["$splent_upstream", UPSTREAM]


def test_every_location_that_proxies_goes_through_the_variable(http):
    proxied = [
        location
        for location in site_server(http).all("location")
        if location.all("proxy_pass")
    ]

    assert proxied
    for location in proxied:
        assert location.one("proxy_pass").args == ["http://$splent_upstream"]


# ── Hosts (PL-8) ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("host", ["hub.example.org", "www.hub.example.org"])
def test_the_configured_names_reach_the_site(http, host):
    server = server_for(http, host)

    assert server is site_server(http)
    assert "default_server" not in server.one("listen").args


@pytest.mark.parametrize("host", ["attacker.example", "203.0.113.7", ""])
def test_any_other_host_is_refused_before_the_app(http, env, host):
    server = server_for(http, host)

    assert server is default_server(http)
    assert not server.all("location")
    assert not server.all("proxy_pass")
    code = server.one("return").args[0]
    assert code == ("444" if env == "prod" else "421")


def run_redirects(tmp_path, names, server_name=SERVER_NAME):
    environment = dict(
        os.environ,
        NGINX_REDIRECT_SERVER_NAMES=names,
        NGINX_SERVER_NAME=server_name,
        SPLENT_REDIRECTS_DIR=str(tmp_path),
    )
    return subprocess.run(
        ["sh", str(REDIRECTS_SCRIPT)], env=environment, capture_output=True, text=True
    )


@pytest.fixture
def sh():
    if shutil.which("sh") is None:
        pytest.skip("no sh to run the entrypoint script with")


def test_the_templates_include_the_redirects(http):
    includes = [d.args for d in http.all("include")]
    assert ["/etc/nginx/redirects/*.conf"] in includes


def test_no_other_name_means_no_redirect(tmp_path, sh):
    assert run_redirects(tmp_path, "").returncode == 0
    assert (tmp_path / "redirects.conf").read_text() == ""


def test_an_other_name_is_sent_to_the_canonical_one(http, tmp_path, sh):
    result = run_redirects(tmp_path, "hub.example.net, old.example.org")
    assert result.returncode == 0, result.stderr
    # The redirects file is read into the http block, as the include does.
    redirect = parse((tmp_path / "redirects.conf").read_text()).one("server")
    http.block.append(redirect)

    for host in ("hub.example.net", "old.example.org"):
        server = server_for(http, host)
        assert server is redirect
        assert not server.all("location") and not server.all("proxy_pass")
        # The first name of NGINX_SERVER_NAME, with the scheme the request
        # came with (the terminator's, when it is trusted).
        assert server.one("return").args == [
            "301",
            "$forwarded_proto://hub.example.org$request_uri",
        ]
        assert server.one("access_log").args[-1] == "splent"
    assert server_for(http, "www.hub.example.org") is site_server(http)


@pytest.mark.parametrize(
    "names, server_name, complaint",
    [
        ("hub.example.net}evil", SERVER_NAME, "is not a host name"),
        ("hub.example.net/x", SERVER_NAME, "is not a host name"),
        ("hub.example.net {", SERVER_NAME, "is not a host name"),
        ("hub.example.net", "", "must be a plain host name"),
        ("hub.example.net", "~^(.+)$", "must be a plain host name"),
        ("hub.example.net", "*.example.org", "must be a plain host name"),
    ],
)
def test_a_name_that_is_not_a_host_stops_the_container(
    tmp_path, sh, names, server_name, complaint
):
    result = run_redirects(tmp_path, names, server_name)
    assert result.returncode == 1
    assert complaint in result.stderr
    assert (tmp_path / "redirects.conf").read_text() == ""


def test_the_image_ships_the_redirects_script():
    image = (DOCKER / "Dockerfile.prod").read_text(encoding="utf-8")
    dev = (DOCKER / "docker-compose.dev.yml").read_text(encoding="utf-8")

    assert "/docker-entrypoint.d/16-splent-redirects.sh" in image
    assert "/etc/nginx/redirects" in image
    assert "16-splent-redirects.sh:/docker-entrypoint.d/16-splent-redirects.sh" in dev


# ── Healthcheck ─────────────────────────────────────────────────────────────


def test_the_healthcheck_is_answered_on_loopback_only(http):
    server = health_server(http)

    assert server.one("listen").args == ["127.0.0.1:8080"]
    location = location_for(server, "/healthz")
    assert location.one("return").args == ["200", "ok\n"]
    assert location_for(server, "/admin").one("return").args == ["404"]
    assert not any(location.all("proxy_pass") for location in server.all("location"))


def test_compose_checks_the_loopback_server(env):
    compose = (DOCKER / f"docker-compose.{env}.yml").read_text(encoding="utf-8")
    assert "http://127.0.0.1:8080/healthz" in compose
    assert "8080" not in compose.split("healthcheck:")[0], "never published"


def test_there_is_one_default_server(http):
    defaults = [s for s in servers(http) if "default_server" in s.one("listen").args]

    assert len(defaults) == 1
    assert defaults[0].one("server_name").args == ["_"]


# ── Timeouts (PA-6) ─────────────────────────────────────────────────────────

LONG = [
    "/datasets/upload",
    "/dataset/edit/12",
    "/dataset/12/new-version",
    "/datasets/sync/12",
    "/datasets/retry-sync/12",
    "/api/v1/datasets/12/publish",
    "/api/v1/datasets/12/new-version",
    "/datasets/download/12",
    "/datasets/download/all",
]

SHORT = [
    "/",
    "/explore",
    "/datasets/list",
    "/doi/10.5281/zenodo.123",
    "/dataset/12/hubfile/3/replace",
    "/api/v1/datasets/12",
    "/api/v1/datasets/upload",
    "/datasets/download/12/extra",
    "/hubfiles/download/3",
]


@pytest.mark.parametrize("path", LONG)
def test_publishing_and_zips_get_the_long_timeout(http, path):
    server = site_server(http)
    location = location_for(server, path)

    assert effective(server, location, "proxy_read_timeout") == [LONG_TIMEOUT]
    assert effective(server, location, "proxy_send_timeout") == [LONG_TIMEOUT]


@pytest.mark.parametrize("path", SHORT)
def test_everything_else_keeps_the_short_timeout(http, path):
    server = site_server(http)
    location = location_for(server, path)

    assert effective(server, location, "proxy_read_timeout") == [SHORT_TIMEOUT]


def test_the_long_timeout_is_above_zenodos_first_publication():
    """Four calls of 5 + 30 s and an upload of 5 + 90 s, zenodo's defaults."""
    assert int(LONG_TIMEOUT.rstrip("s")) > 4 * (5 + 30) + (5 + 90)


# ── Rate limit (FW-3) ───────────────────────────────────────────────────────

LIMITED = [
    "/login",
    "/signup",
    "/signup/",
    "/reset/forgot",
    "/captcha/image",
    "/captcha/generate",
]
UNLIMITED = [
    "/",
    "/logout",
    "/loginx",
    "/orcid/login",
    "/reset/password/abc",
    "/api/v1/auth/whoami",
    "/explore",
]


def test_the_zone_counts_client_addresses(http):
    (zone,) = http.all("limit_req_zone")

    assert zone.args[0] == "$binary_remote_addr"
    assert "zone=splent_auth:10m" in zone.args
    assert "rate=60r/m" in zone.args


def test_a_rejected_request_gets_429(http):
    assert site_server(http).one("limit_req_status").args == ["429"]


@pytest.mark.parametrize("path", LIMITED)
def test_the_account_forms_are_limited(http, path):
    location = location_for(site_server(http), path)

    assert location.one("limit_req").args == ["zone=splent_auth", "burst=30", "nodelay"]


@pytest.mark.parametrize("path", UNLIMITED)
def test_the_rest_of_the_site_is_not(http, path):
    assert not location_for(site_server(http), path).all("limit_req")


# ── Forwarded headers and request id (OB-4) ─────────────────────────────────


def test_every_location_inherits_the_proxy_headers(http):
    server = site_server(http)
    headers = {d.args[0]: d.args[1] for d in server.all("proxy_set_header")}

    assert headers["Host"] == "$host"
    assert headers["X-Forwarded-For"] == "$remote_addr"
    assert headers["X-Forwarded-Proto"] == "$forwarded_proto"
    # The name the request matched a server by, never what a peer says.
    assert headers["X-Forwarded-Host"] == "$host"
    assert headers["X-Request-ID"] == "$splent_request_id"
    for location in server.all("location"):
        assert not location.all("proxy_set_header"), location.args


def test_a_trusted_proxy_names_the_client(http):
    assert http.one("real_ip_header").args == ["X-Forwarded-For"]
    assert http.one("real_ip_recursive").args == ["on"]
    assert ["/etc/nginx/trusted_proxies/realip.conf"] in [
        d.args for d in http.all("include")
    ]
    geo = http.one("geo")
    assert geo.args == ["$realip_remote_addr", "$from_trusted_proxy"]
    assert geo.one("include").args == ["/etc/nginx/trusted_proxies/trusted.conf"]


def test_the_browser_gets_the_request_id(http):
    headers = [d.args for d in site_server(http).all("add_header")]

    assert ["X-Request-ID", "$splent_request_id", "always"] in headers


@pytest.mark.parametrize(
    "trusted, sent, kept",
    [
        ("1", "frontal-7f3a", True),
        ("0", "frontal-7f3a", False),
        ("1", "", False),
        ("1", 'two words"', False),
        ("1", "x" * 129, False),
    ],
    ids=["trusted", "untrusted", "missing", "not a token", "too long"],
)
def test_only_a_trusted_proxy_chooses_the_request_id(http, trusted, sent, kept):
    own = "0123456789abcdef0123456789abcdef"
    variables = Variables(
        http,
        {"from_trusted_proxy": trusted, "http_x_request_id": sent, "request_id": own},
    )

    assert variables["splent_request_id"] == (sent if kept else own)


# ── Access log (FW-4) ───────────────────────────────────────────────────────


def test_every_server_writes_the_redacted_format(http):
    for server in servers(http):
        assert server.one("access_log").args[-1] == "splent"


def test_the_format_writes_no_raw_address_and_no_credential(http):
    (log_format,) = [d for d in http.all("log_format") if d.args[0] == "splent"]
    used = {m[0] or m[2] for m in VARIABLE.findall("".join(log_format.args[1:]))}

    assert not used & {
        "request",
        "request_uri",
        "uri",
        "args",
        "query_string",
        "http_referer",
        "http_authorization",
        "http_cookie",
        "http_x_api_key",
    }
    assert {"loggable_path", "loggable_query", "loggable_referer"} <= used
    assert "splent_request_id" in used


@pytest.mark.parametrize(
    "request_fields, secrets, shown",
    [
        (
            {"uri": "/reset/password/IjEi.ZxY9Aw.s3cr3t"},
            ["IjEi.ZxY9Aw.s3cr3t"],
            "GET /reset/password/*** HTTP/1.1",
        ),
        (
            {"uri": "/confirm_user/eyJhbGciOi.s3cr3t"},
            ["eyJhbGciOi.s3cr3t"],
            "GET /confirm_user/*** HTTP/1.1",
        ),
        (
            {"uri": "/account/complete-signup/c0mpl3te"},
            ["c0mpl3te"],
            "GET /account/complete-signup/*** HTTP/1.1",
        ),
        (
            {"uri": "/orcid/authorize", "args": "code=AbC123&state=XyZ789"},
            ["AbC123", "XyZ789"],
            "GET /orcid/authorize?code=***&state=*** HTTP/1.1",
        ),
        (
            {"uri": "/api/v1/datasets", "args": "page=2&token=t0k3n&per_page=5"},
            ["t0k3n"],
            "GET /api/v1/datasets?page=2&token=***&per_page=5 HTTP/1.1",
        ),
        (
            {
                "uri": "/api/v1/datasets",
                "args": "API_KEY=k3y&access_token=4cc3ss&state=st4te&page=1",
            },
            ["k3y", "4cc3ss", "st4te"],
            "GET /api/v1/datasets?API_KEY=***&access_token=***&state=***&page=1 HTTP/1.1",
        ),
        (
            {"uri": "/x", "args": "token=a1a1&key=b2b2&secret=c3c3&password=d4d4"},
            ["a1a1", "b2b2", "c3c3", "d4d4"],
            "GET /x?*** HTTP/1.1",
        ),
        (
            {
                "uri": "/static/css/app.css",
                "http_referer": "https://hub.example.org/reset/password/r3f3r3r",
            },
            ["r3f3r3r"],
            '"https://hub.example.org/reset/password/***"',
        ),
        (
            {
                "uri": "/static/css/app.css",
                "http_referer": "https://hub.example.org/api?page=1&api_key=r3fk3y",
            },
            ["r3fk3y", "page=1"],
            '"https://hub.example.org/api?***"',
        ),
    ],
    ids=[
        "reset",
        "confirmation",
        "complete sign-up",
        "oauth callback",
        "api token",
        "three secrets",
        "four secrets",
        "referer path",
        "referer query",
    ],
)
def test_the_log_line_carries_no_token(http, request_fields, secrets, shown):
    line = log_line(http, **request_fields)

    for secret in secrets:
        assert secret not in line
    assert shown in line


def test_an_ordinary_request_is_logged_as_it_came(http):
    line = log_line(
        http,
        uri="/explore",
        args="query=uvl&page=2",
        http_referer="https://hub.example.org/",
    )

    assert '"GET /explore?query=uvl&page=2 HTTP/1.1"' in line
    assert '"https://hub.example.org/"' in line
    assert "request_id=0123456789abcdef0123456789abcdef" in line


def test_a_request_without_a_query_shows_no_question_mark(http):
    assert '"GET /explore HTTP/1.1"' in log_line(http, uri="/explore")


def test_a_request_without_a_referer_logs_a_dash(http):
    assert '"GET /explore HTTP/1.1" <status> <body_bytes_sent> "-"' in log_line(
        http, uri="/explore"
    )


# ── What only one environment has ───────────────────────────────────────────


def test_production_serves_the_acme_challenge_on_the_site():
    http = parse(render(template_text("prod"), compose_environment("prod")))
    location = location_for(site_server(http), "/.well-known/acme-challenge/x")

    assert location.args == ["/.well-known/acme-challenge/"]
    assert location.one("root").args == ["/var/www/certbot"]


def test_development_upgrades_websockets_and_closes_the_rest():
    http = parse(render(template_text("dev"), compose_environment("dev")))
    headers = {d.args[0]: d.args[1] for d in site_server(http).all("proxy_set_header")}

    assert headers["Connection"] == "$connection_upgrade"
    assert Variables(http, {"http_upgrade": "websocket"})["connection_upgrade"] == (
        "upgrade"
    )
    assert Variables(http, {"http_upgrade": ""})["connection_upgrade"] == "close"


def test_development_explains_a_refused_host():
    http = parse(render(template_text("dev"), compose_environment("dev")))
    text = default_server(http).one("return").args[1]

    assert SERVER_NAME in text
    assert "NGINX_SERVER_NAME" in text
