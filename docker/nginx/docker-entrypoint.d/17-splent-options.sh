#!/bin/sh
# Write the parts of the server that depend on the product. The server
# templates include both files.
#
#   guarded-forms.conf  the rate limit on the forms of NGINX_GUARDED_PATHS,
#                       unless NGINX_GUARD_FORMS is false.
#   long-requests.conf  the longer timeout of NGINX_LONG_REQUEST_PATHS.
#
# Both lists hold regular expressions separated by commas, each a whole
# path without its first slash ("reports/\d+/export"). The SPLENT CLI fills
# them with the views the features of the product mark. They go into nginx's
# configuration as they are, so one that could end the directive stops the
# container.
#
# It also checks what the product says of where this server stands.
# NGINX_EXPOSURE=behind_proxy with no trusted proxy would count every
# visitor as one client, the proxy, and limit them together.
#
# SPLENT_OPTIONS_DIR moves the output, which the feature's tests use; the
# templates read /etc/nginx/options.
set -e
set -f

me=17-splent-options.sh
out_dir=${SPLENT_OPTIONS_DIR:-/etc/nginx/options}
mkdir -p "$out_dir"
: > "$out_dir/guarded-forms.conf"
: > "$out_dir/long-requests.conf"

fail() {
    echo "$me: $1" >&2
    exit 1
}

# The list of the variable $1, whose value is $2, as one expression.
one_expression() {
    joined=
    old_ifs=$IFS
    IFS=,
    for path in $2; do
        path=$(printf '%s' "$path" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')
        [ -n "$path" ] || continue
        case "$path" in
            /*) fail "'$path' in $1 starts with a slash, and it is written without it" ;;
        esac
        if printf '%s' "$path" | LC_ALL=C grep -q '[^][A-Za-z0-9_/.?:()|\\+*^-]'; then
            fail "'$path' in $1 has a character a path expression does not take"
        fi
        joined="${joined:+$joined|}$path"
    done
    IFS=$old_ifs
}

# No default here: the feature's [tool.splent.config] holds them, and the
# CLI writes them, with what the product decides, in the environment.
for value in "NGINX_EXPOSURE=${NGINX_EXPOSURE:-}" \
    "NGINX_MAX_BODY_SIZE=${NGINX_MAX_BODY_SIZE:-}" \
    "NGINX_GUARD_FORMS=${NGINX_GUARD_FORMS:-}" \
    "NGINX_AUTH_RATE_BURST=${NGINX_AUTH_RATE_BURST:-}" \
    "NGINX_LONG_REQUEST_TIMEOUT=${NGINX_LONG_REQUEST_TIMEOUT:-}"; do
    [ -n "${value#*=}" ] || fail "${value%%=*} is empty. splent product:env --merge writes it in development and product:build in production"
done

case "$NGINX_EXPOSURE" in
    behind_proxy)
        [ -n "${NGINX_TRUSTED_PROXY_CIDRS:-}" ] || fail "NGINX_EXPOSURE is behind_proxy and NGINX_TRUSTED_PROXY_CIDRS is empty, so every visitor would count as the proxy" ;;
    edge) ;;
    *) fail "NGINX_EXPOSURE is '$NGINX_EXPOSURE', and it is edge or behind_proxy" ;;
esac

size=$NGINX_MAX_BODY_SIZE
number=${size%[kKmMgG]}
case "$number" in
    ''|*[!0-9]*) fail "NGINX_MAX_BODY_SIZE is '$size', and it is a size such as 256M or 2G" ;;
esac

one_expression NGINX_GUARDED_PATHS "${NGINX_GUARDED_PATHS:-}"
case "$(printf '%s' "$NGINX_GUARD_FORMS" | tr 'A-Z' 'a-z')" in
    true|yes|on|1)
        if [ -n "$joined" ]; then
            {
                printf 'location ~ ^/(?:%s)/?$ {\n' "$joined"
                printf '    limit_req zone=splent_auth burst=%s nodelay;\n' "$NGINX_AUTH_RATE_BURST"
                printf '    proxy_pass http://$splent_upstream;\n}\n'
            } > "$out_dir/guarded-forms.conf"
        fi ;;
    false|no|off|0) ;;
    *) fail "NGINX_GUARD_FORMS is '$NGINX_GUARD_FORMS', and it is true or false" ;;
esac

one_expression NGINX_LONG_REQUEST_PATHS "${NGINX_LONG_REQUEST_PATHS:-}"
if [ -n "$joined" ]; then
    {
        printf 'location ~ ^/(?:%s)/?$ {\n' "$joined"
        printf '    proxy_read_timeout %s;\n' "$NGINX_LONG_REQUEST_TIMEOUT"
        printf '    proxy_send_timeout %s;\n' "$NGINX_LONG_REQUEST_TIMEOUT"
        printf '    proxy_pass http://$splent_upstream;\n}\n'
    } > "$out_dir/long-requests.conf"
fi
