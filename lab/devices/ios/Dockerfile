# Lab only: an emulated Cisco IOS-XE command line over SSH (emulator.py). Contains no Cisco software.
FROM debian:trixie-slim@sha256:353279db7fe205451ab3aaf24621c31ce51c344b72fc8a1e9e8003dc03833747
RUN apt-get update -qq \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends python3-asyncssh \
 && rm -rf /var/lib/apt/lists/* \
 && mkdir -p /var/lib/ios
COPY emulator.py contract.py /usr/local/lib/
ENTRYPOINT ["python3", "/usr/local/lib/emulator.py"]
