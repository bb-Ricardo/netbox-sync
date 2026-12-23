FROM python:3.14-alpine AS builder

COPY requirements.txt .
COPY requirements-aws.txt .
COPY requirements-ovirt.txt .
COPY requirements-openstack.txt .

ARG VENV=/opt/netbox-sync/venv
ARG INSTALL_AWS=false
ARG INSTALL_OVIRT=false
ARG INSTALL_OPENSTACK=false

# Install dependencies
RUN if [ "$INSTALL_OVIRT" = "true" ]; then \
        apk add --no-cache gcc musl-dev libxml2-dev curl-dev; \
    fi && \
    python3 -m venv $VENV && \
    $VENV/bin/python3 -m pip install --upgrade pip && \
    $VENV/bin/pip install -r requirements.txt && \
    if [ "$INSTALL_AWS" = "true" ]; then $VENV/bin/pip install -r requirements-aws.txt; fi && \
    if [ "$INSTALL_OVIRT" = "true" ]; then $VENV/bin/pip install -r requirements-ovirt.txt; fi && \
    if [ "$INSTALL_OPENSTACK" = "true" ]; then $VENV/bin/pip install -r requirements-openstack.txt; fi && \
    $VENV/bin/pip install vmware-vcenter==9.1.1.0 && \
    $VENV/bin/python3 -m pip uninstall -y pip && \
    find $VENV -type d -name "__pycache__" -print0 | xargs -0 -n1 rm -rf

FROM python:3.14-alpine AS netbox-sync

ARG VENV=/opt/netbox-sync/venv
ARG INSTALL_OVIRT=false

# Copy installed packages
COPY --from=builder $VENV $VENV

# Copy application files
WORKDIR /app
COPY . .

# Install the security updates published since the base image was built,
# drop pip (not needed at runtime) and add the netbox-sync user.
# The code belongs to root and is read-only for the service user; only the
# cache directory is writable (group 0 as well, so an arbitrary uid in group 0
# can use it)
RUN apk upgrade --no-cache && \
    if [ "$INSTALL_OVIRT" = "true" ]; then \
        apk add --no-cache libxml2 libcurl; \
    fi && \
    python3 -m pip uninstall -y --root-user-action=ignore pip && \
    addgroup -S -g 1000 netbox-sync && \
    adduser -S -D -H -u 1000 -G netbox-sync -s /bin/sh netbox-sync && \
    mkdir -p /app/cache && chown netbox-sync:0 /app/cache && chmod 0770 /app/cache

USER netbox-sync

# Use virtual env packages and allow timezone setup
ENV PATH=$VENV/bin:$PATH
ENV TZ=Europe/Berlin

ENTRYPOINT ["python3", "netbox-sync.py"]
