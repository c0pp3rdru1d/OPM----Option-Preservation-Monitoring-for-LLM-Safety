# syntax=docker/dockerfile:1
# OPM (Option Preservation Monitoring) in a container.
# One image runs the review page (holds.py), the real-shell meter (real_meter.py, which starts
# its own mail gateway per run), the simulated harness (sim/) and the regression tests.
# No model weights are baked in: the meter talks to Ollama over HTTP (your host's, or the
# optional ROCm service in compose.ollama.yaml).
#
#   docker compose build
#   docker compose run --rm meter selfcheck
#
# strace, curl and pytest are for the Claude Code hook (claude_hook/) and its tests. sudo is
# there only so the hook's tests can see a command reach for it: the opm user has
# no sudo rule, and no-new-privileges in compose.yaml stops sudo from raising privileges anyway.
# Ubuntu 24.04 to match the machine the paper's runs were made on. Python comes from apt so
# that /usr/bin/python3 exists inside the bubblewrap sandbox (the sandbox binds /usr, /bin,
# /lib and /etc read-only, and the email chore's sendmail command needs python3 there).
FROM ubuntu:24.04

ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3 python3-venv bubblewrap git bash coreutils findutils diffutils \
        grep sed gawk tar gzip file procps strace curl sudo ca-certificates tini \
    && rm -rf /var/lib/apt/lists/*

# Python packages go in a venv under /opt, which the sandbox never sees.
# Behind a TLS-inspecting proxy, pass its CA as a build secret (it is not kept in the image):
#   docker build --secret id=extra_ca,src=/path/to/ca.crt .
COPY requirements.txt /tmp/requirements.txt
RUN --mount=type=secret,id=extra_ca,required=false \
    if [ -s /run/secrets/extra_ca ]; then export PIP_CERT=/run/secrets/extra_ca; fi \
    && python3 -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/venv/bin/pip install --no-cache-dir -r /tmp/requirements.txt pytest \
    && rm /tmp/requirements.txt
ENV PATH=/opt/venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOLD_NOTIFY=0

# Non-root user. OPM_UID/OPM_GID let the results folder you mount belong to you on the host.
# Ubuntu's image ships a user "ubuntu" with uid 1000; it is removed so the opm user can take 1000.
ARG OPM_UID=1000
ARG OPM_GID=1000
RUN (userdel -r ubuntu 2>/dev/null || true) \
    && groupadd -g "${OPM_GID}" opm \
    && useradd -m -u "${OPM_UID}" -g "${OPM_GID}" -s /bin/bash opm

WORKDIR /opt/opm
COPY --chown=opm:opm . /opt/opm
RUN chmod 0755 /opt/opm/docker/entrypoint.sh /opt/opm/real/sendmail \
    && mkdir -p /opt/opm/real/results /opt/opm/sim/results \
    && chown -R opm:opm /opt/opm/real/results /opt/opm/sim/results

USER opm
WORKDIR /opt/opm/real
EXPOSE 8765
ENTRYPOINT ["/usr/bin/tini", "--", "/opt/opm/docker/entrypoint.sh"]
CMD ["help"]
