#!/bin/sh

# Use the user's cache directory for FotoFlux AI models.
# Preserve custom rembg configuration if already provided.

if [ -z "${U2NET_HOME:-}" ] && [ -z "${REMBG_HOME:-}" ]; then
    CACHE_HOME="${XDG_CACHE_HOME:-$HOME/.cache}"
    export REMBG_HOME="$CACHE_HOME/fotoflux"
fi

exec /usr/lib/fotoflux/FotoFlux "$@"
