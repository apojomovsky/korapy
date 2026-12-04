# syntax=docker/dockerfile:1
# korapy-tui build (docs/20, T1).
#
# Pinned by digest, recorded after a real pull on 2026-12-02:
# rust 1.97-slim. Re-pin deliberately, never floating.
FROM rust@sha256:8e8cf8f7fd54a2d23d5a743b3a03f56e26b6c774276c33fa0595111704ebb15c AS build

# Cache isolation: the crate target dir is deliberately not a
# cache mount. A shared target cache lets cargo's mtime freshness
# hand a build the compiled artifacts (and test binaries) of
# another worktree's sources, so each image build compiles from its
# own COPY'd sources. Only the crate registry is cached: crates
# are content-addressed downloads, safe to share across trees.

# The build context is tui/; the crate lives at /repo/tui so the
# repo-relative test paths (fixture, web words table, web home view,
# crate README) resolve as on the host. The web files arrive as a
# named build context (see the `tui` Makefile target), so the
# contract tests read the same files as on the host.
WORKDIR /repo/tui
COPY Cargo.toml Cargo.lock ./
COPY README.md ./
COPY src ./src
COPY tests ./tests
COPY --from=fixture dashboard-fixture.json /repo/docs/assets/dashboard-fixture.json
COPY --from=words words.js /repo/src/korapy/web/next/words.js
COPY --from=words home.js /repo/src/korapy/web/next/home.js

ENV CARGO_BUILD_JOBS=2
# The `tui` Makefile target copies the release binary out of the
# image, so the build exports it to the in-image layer path
# `/repo/korapy-tui`, which `make tui` copies to
# `tui/target/korapy-tui` on the host (pinned by
# `tests/test_tui_contract.py`).
#
# No musl static build: this slim image is glibc and carries no
# musl target toolchain, so the export stays a glibc binary
# installed by plain file copy. On a host with an older glibc
# than slim, rebuild it there with `make tui`.
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    cargo fetch --locked && \
    cargo test --locked --offline && \
    cargo build --locked --offline --release && \
    cp target/release/korapy-tui /repo/korapy-tui && \
    /repo/korapy-tui --version | grep -q "(api 1 schema 13)"
