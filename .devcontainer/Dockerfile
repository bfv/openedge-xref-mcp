FROM mcr.microsoft.com/devcontainers/python:3.14-bookworm

# Pinned uv binary from the official image instead of piping an install script into sh.
COPY --from=ghcr.io/astral-sh/uv:0.13.15 /uv /uvx /usr/local/bin/
