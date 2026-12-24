#!/bin/bash
# Call from the host. Use a disposable container with loopback only.
set -euo pipefail
role="$(cd "$(dirname "$0")/.." && pwd)"
image=ghcr.io/mailcow/postfix@sha256:32d3ec02518c05c88f4fc7ef21209c44a6c7ad69541dc0b6a245e42d049ad469
python3 -I -B - "$role" <<'PY' | rbx-build-cache podman --rm --pull=never --network=none -i --entrypoint /bin/bash -- "$image" -se
import jinja2, pathlib, sys
role=pathlib.Path(sys.argv[1])
env=jinja2.Environment(trim_blocks=True, undefined=jinja2.StrictUndefined)
env.filters['bool']=bool
tmpl=env.from_string((role/'templates/extra.cf.j2').read_text())
def render(flag):
    return tmpl.render(mailcow_hostname='test.invalid',mailcow_relay_host='127.0.0.1',
                       mailcow_relay_port=1587, mailcow_zugbrief_relay_enabled=flag)
assert 'pipemap' not in render(False)
assert 'smtp_sasl_password_maps = hash:/opt/postfix/conf/sasl_passwd' in render(False)
for file, contents in [('extra.cf',render(True)),('install.sh',(role/'files/zugbrief-sasl.sh').read_text()),
                       ('test.py',(role/'tests/zugbrief-smtp.py').read_text())]:
    print(f"cat > /tmp/{file} <<'TEST_FILE'")
    print(contents)
    print('TEST_FILE')
print('mkdir -p /opt/postfix; cp -a /etc/postfix /opt/postfix/conf; cd /opt/postfix/conf')
print("sed -i '/^smtp .*inet/d; s/  y  /  n  /g' master.cf")
print(r"sed -i '/^myhostname *=\|^relayhost *=\|^smtp_tls_security_level *=\|^inet_protocols *=/d' main.cf; cat /tmp/extra.cf >> main.cf; echo 'inet_protocols = ipv4' >> main.cf")
print("cp main.cf master.cf /etc/postfix/")
print("openssl req -x509 -nodes -newkey rsa:2048 -keyout /tmp/test.key -out /tmp/test.crt -subj /CN=localhost -days 1 >/dev/null 2>&1")
print('touch /tmp/zugbrief-offline; python3 -I -B /tmp/test.py')
PY
