FROM ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd

# The Unix socket is the authorization boundary in this networkless service.
# hadolint ignore=DL3008
RUN apt-get update && apt-get install -y --no-install-recommends pcscd libccid \
    && rm -r /var/lib/apt/lists/* \
    && mkdir -p /run/pcscd
ENTRYPOINT ["/usr/sbin/pcscd", "--foreground", "--disable-polkit"]
