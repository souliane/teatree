#!/usr/bin/env bash
# FACTORY_MCP_SIGN_IN_COMMAND prints a token of the instance's sign-in provider; unset, gcloud's identity token is sent.
if [ -n "${FACTORY_MCP_SIGN_IN_COMMAND:-}" ]; then
    token=$(bash -c "$FACTORY_MCP_SIGN_IN_COMMAND")
else
    token=$(gcloud auth print-identity-token)
fi && printf '{"Authorization":"Bearer %s"}' "$token"
