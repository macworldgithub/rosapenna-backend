#!/usr/bin/env bash
set -Eeuo pipefail
umask 022

service=rosapenna-backend
repo=/var/www/$service
repository=https://github.com/macworldgithub/rosapenna-backend.git
state=$repo/state
env_file=/etc/$service/production.env
domain=brs-backend.omnisuiteai.com
alias_domain=www.$domain
server_ip=31.97.190.36
webroot=/var/www/$service-acme
browser_path=/var/cache/$service/chromium
bin_dir=/opt/$service/bin
unit=/etc/systemd/system/$service.service
site=/etc/nginx/sites-available/$service.conf
enabled_site=/etc/nginx/sites-enabled/$service.conf
cert_dir=/etc/letsencrypt/live/$domain
export UV_NO_MODIFY_PATH=1 UV_CACHE_DIR=/var/cache/$service/uv
export UV_PYTHON_INSTALL_DIR=/opt/$service/python
export PLAYWRIGHT_BROWSERS_PATH=$browser_path PLAYWRIGHT_SKIP_BROWSER_GC=1

log() { printf '%s\n' "$*"; }
fail() { log "$*" >&2; exit 1; }

[[ $EUID == 0 ]] || fail "Run deploy.sh as root or with sudo."
[[ $# == 0 ]] || fail "Usage: deploy.sh (optionally set DEPLOY_REF or CERTBOT_EMAIL)"
exec 9>"/run/lock/$service.deploy.lock"
flock -n 9 || fail "Another deployment is running."

packages=()
require_command() {
    if command -v "$1" >/dev/null; then
        log "Found $1."
    else
        packages+=("$2")
    fi
}

require_command git git
require_command curl curl
require_command nginx nginx
require_command certbot certbot
require_command python3 python3
require_command Xvfb xvfb
require_command xauth xauth
if ((${#packages[@]})); then
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y "${packages[@]}"
else
    log "System commands are already installed."
fi

if command -v uv >/dev/null; then
    uv_bin=$(command -v uv)
elif [[ -x $bin_dir/uv ]]; then
    uv_bin=$bin_dir/uv
else
    work=$(mktemp -d)
    trap 'rm -rf -- "$work"' EXIT
    curl -fsSL --proto '=https' https://astral.sh/uv/0.13.10/install.sh -o "$work/uv-install.sh"
    UV_UNMANAGED_INSTALL="$bin_dir" sh "$work/uv-install.sh"
    uv_bin=$bin_dir/uv
    rm -rf -- "$work"
    trap - EXIT
fi

if id "$service" >/dev/null 2>&1; then
    log "Found service user $service."
else
    useradd --system --user-group --home-dir "/var/lib/$service" --shell /usr/sbin/nologin "$service"
fi
if [[ ! -e $repo ]]; then
    git clone "$repository" "$repo"
elif [[ ! -d $repo/.git ]]; then
    fail "$repo exists without a Git checkout."
fi

install -d -m 0755 "$state/releases" "$webroot" "$browser_path"
install -d -m 0700 -o "$service" -g "$service" "/var/lib/$service"

git -C "$repo" fetch --prune origin
revision=$(git -C "$repo" rev-parse --verify "${DEPLOY_REF:-origin/main}^{commit}")
release=$state/releases/$revision
if [[ -f $release/.build-complete && -x $release/.venv/bin/python ]]; then
    log "Release $revision already has its locked dependencies."
else
    install -d -m 0755 "$release"
    git -C "$repo" archive "$revision" | tar -xf - -C "$release"
    cd "$release"
    if python3 -c 'import sys; sys.exit(sys.version_info < (3, 13))'; then
        interpreter=$(command -v python3)
    else
        interpreter=$(<.python-version)
    fi
    "$uv_bin" sync --locked --no-dev --no-install-project --python "$interpreter"
    touch .build-complete
fi

cd "$release"
python=$release/.venv/bin/python
browser_smoke() {
    runuser -u "$service" -- xvfb-run -a "$python" - <<'PY'
from playwright.sync_api import sync_playwright

with sync_playwright() as playwright:
    for headless in (True, False):
        with playwright.chromium.launch(headless=headless, timeout=10_000) as browser:
            browser.new_page().goto("about:blank")
PY
}

if browser_smoke >/dev/null 2>&1; then
    log "Playwright Chromium and its system libraries are already operational."
else
    "$python" -m playwright install chromium
    if browser_smoke >/dev/null 2>&1; then
        log "Chromium system libraries are already installed."
    else
        "$python" -m playwright install-deps chromium
        browser_smoke
    fi
fi

[[ -f $env_file && ! -L $env_file ]] || fail "Release prepared. Install the production environment at $env_file and rerun deploy.sh."
chown root:root "$env_file"
chmod 0600 "$env_file"

work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

switch_release() {
    ln -sfn "$1" "$state/current.next"
    mv -Tf "$state/current.next" "$state/current"
}

wait_for_api() {
    for _ in {1..30}; do
        if systemctl is-active --quiet "$service" &&
            curl -fsS --max-time 3 http://127.0.0.1:4040/ready >/dev/null 2>&1; then
            return 0
        fi
        sleep 2
    done
    return 1
}

previous_release=$(readlink "$state/current" || true)
env_digest=$(sha256sum "$env_file")
if [[ $previous_release == "$release" ]] && cmp -s "$unit" "$release/deploy/$service.service" &&
    [[ -f $state/active-env && $(<"$state/active-env") == "$env_digest" ]] && wait_for_api; then
    log "Release $revision is already running with this configuration."
else
    if [[ -f $unit ]]; then
        cp -p "$unit" "$work/previous-unit"
    fi
    install -m 0644 "$release/deploy/$service.service" "$unit"
    switch_release "$release"
    systemctl daemon-reload
    if systemctl restart "$service" && wait_for_api; then
        systemctl enable "$service"
        (umask 077; printf '%s\n' "$env_digest" > "$state/active-env")
        log "API and MongoDB readiness verified for $revision."
    else
        systemctl stop "$service" || true
        if [[ -n $previous_release && -f $work/previous-unit ]]; then
            switch_release "$previous_release"
            install -m 0644 "$work/previous-unit" "$unit"
            systemctl daemon-reload
            if systemctl start "$service" && wait_for_api; then
                log "Restored the previous release."
            else
                log "The previous release could not start with the current environment."
            fi
        else
            rm -f -- "$state/current" "$unit"
            systemctl daemon-reload
        fi
        fail "Release failed readiness. Inspect journalctl -u $service."
    fi
fi

render_nginx() {
    local tls=$1
    cat <<EOF
log_format rosapenna_backend '\$remote_addr \$request_method \$status \$body_bytes_sent \$request_time';

server {
    listen 80;
    listen [::]:80;
    server_name $domain $alias_domain;
    access_log /var/log/nginx/$service.access.log rosapenna_backend;
    server_tokens off;

    location ^~ /.well-known/acme-challenge/ {
        root $webroot;
        try_files \$uri =404;
    }
EOF
    if [[ $tls == yes ]]; then
        cat <<EOF
    location / { return 308 https://\$host\$request_uri; }
}

server {
    listen 443 ssl;
    listen [::]:443 ssl;
    server_name $domain $alias_domain;
    ssl_certificate $cert_dir/fullchain.pem;
    ssl_certificate_key $cert_dir/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    access_log /var/log/nginx/$service.access.log rosapenna_backend;
    server_tokens off;
    client_max_body_size 1m;
    add_header Strict-Transport-Security "max-age=31536000" always;
    add_header X-Content-Type-Options nosniff always;
    add_header Referrer-Policy no-referrer always;

    location / {
EOF
        cat "$release/deploy/nginx-proxy.conf"
        printf '    }\n}\n'
    else
        printf '    location = /health {\n'
        cat "$release/deploy/nginx-proxy.conf"
        printf '    }\n    location / { return 503; }\n}\n'
    fi
}

install_nginx() {
    render_nginx "$1" > "$work/site"
    if cmp -s "$site" "$work/site" && [[ $(readlink "$enabled_site" || true) == "$site" ]] &&
        systemctl is-active --quiet nginx; then
        return
    fi
    local added_link=no
    if [[ -f $site ]]; then
        cp -p "$site" "$work/previous-site"
    fi
    if [[ ! -e $enabled_site && ! -L $enabled_site ]]; then
        ln -s "$site" "$enabled_site"
        added_link=yes
    elif [[ $(readlink "$enabled_site" || true) != "$site" ]]; then
        fail "Unexpected Nginx entry at $enabled_site."
    fi
    install -m 0644 "$work/site" "$site"
    if nginx -t && (systemctl reload nginx || systemctl start nginx); then
        rm -f -- "$work/previous-site"
    else
        if [[ -f $work/previous-site ]]; then
            mv -f "$work/previous-site" "$site"
        else
            rm -f -- "$site"
        fi
        if [[ $added_link == yes ]]; then
            rm -f -- "$enabled_site"
        fi
        fail "Nginx rejected the new site configuration."
    fi
}

has_certificate() {
    [[ -s $cert_dir/fullchain.pem && -s $cert_dir/privkey.pem ]]
}

probe_nginx() {
    local hostname=$1 scheme=$2 port=$3 path=$4
    # A graceful reload can return before the new workers accept connections.
    curl -fsS --retry 5 --retry-all-errors --retry-delay 1 --max-time 5 \
        --resolve "$hostname:$port:127.0.0.1" "$scheme://$hostname$path"
    printf '\n'
}

if has_certificate; then
    install_nginx yes
else
    install_nginx no
fi

if ! has_certificate; then
    if getent ahostsv4 "$domain" | awk -v ip="$server_ip" '$1 == ip { found=1 } END { exit !found }' &&
        getent ahostsv4 "$alias_domain" | awk -v ip="$server_ip" '$1 == ip { found=1 } END { exit !found }'; then
        cert_args=()
        if [[ -n ${CERTBOT_EMAIL:-} ]]; then
            cert_args+=(--email "$CERTBOT_EMAIL")
        fi
        certbot certonly --non-interactive --agree-tos --webroot -w "$webroot" \
            --cert-name "$domain" -d "$domain" -d "$alias_domain" "${cert_args[@]}"
        install_nginx yes
    else
        log "TLS pending. Point both $domain and $alias_domain to $server_ip, then rerun deploy.sh."
        for hostname in "$domain" "$alias_domain"; do
            probe_nginx "$hostname" http 80 /health
        done
        exit 0
    fi
fi

install -d -m 0755 /etc/letsencrypt/renewal-hooks/deploy
cat > "$work/renew" <<EOF
#!/bin/sh
[ "\${RENEWED_LINEAGE:-}" = "$cert_dir" ] || exit 0
nginx -t && systemctl reload nginx
EOF
install -m 0755 "$work/renew" "/etc/letsencrypt/renewal-hooks/deploy/$service"
if systemctl cat certbot.timer >/dev/null 2>&1; then
    if systemctl is-active --quiet certbot.timer; then
        log "Certbot renewal timer is already active."
    else
        systemctl enable --now certbot.timer
    fi
fi

for hostname in "$domain" "$alias_domain"; do
    probe_nginx "$hostname" https 443 /ready
done
log "Deployed https://$domain and https://$alias_domain."
