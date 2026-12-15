#!/bin/sh
# Loaded by the entrypoint. Values live only in the packaged profile registry.
validate_crypto_list() {
    list=$1
    kind=$2
    case "${list}" in
        ''|:*|*:|*::* ) fatal "empty ${kind} allowlist member" ;;
    esac
    remaining=${list}
    seen=:
    while test -n "${remaining}"; do
        item=${remaining%%:*}
        case "${seen}" in *:"${item}":*) fatal "duplicate ${kind}: ${item}" ;; esac
        seen=${seen}${item}:
        case "${kind}:${item}" in
            group:X25519MLKEM768|group:X25519|group:prime256v1|\
            suite:TLS_AES_256_GCM_SHA384|suite:TLS_CHACHA20_POLY1305_SHA256|suite:TLS_AES_128_GCM_SHA256|\
            legacy:ECDHE-RSA-AES256-GCM-SHA384|legacy:ECDHE-ECDSA-AES256-GCM-SHA384) ;;
            *) fatal "unknown or weak ${kind}: ${item}" ;;
        esac
        case "${remaining}" in *:*) remaining=${remaining#*:} ;; *) remaining= ;; esac
    done
}

resolve_crypto_profile() {
    registry=$1
    crypto_profile=${POSTGRESQL_CRYPTO_PROFILE-hybrid-pq}
    legacy_outside=${POSTGRESQL_TLS_LEGACY_OUTSIDE_CLIENTS-false}
    case "${legacy_outside}" in true|false) ;; *) fatal 'POSTGRESQL_TLS_LEGACY_OUTSIDE_CLIENTS must be true or false' ;; esac
    found=false
    names=:
    while IFS='|' read -r name minimum maximum groups suites legacy extra; do
        case "${name}" in ''|'#'*) continue ;; esac
        case "${name}" in hybrid-pq|classical-compat) ;; *) fatal "unavailable crypto profile: ${name}" ;; esac
        case "${names}" in *:"${name}":*) fatal "duplicate crypto profile: ${name}" ;; esac
        names=${names}${name}:
        test -z "${extra}" || fatal 'unexpected crypto profile field'
        test "${minimum}:${maximum}" = TLSv1.3:TLSv1.3 || fatal 'crypto profiles require TLSv1.3 only'
        validate_crypto_list "${groups}" group
        validate_crypto_list "${suites}" suite
        validate_crypto_list "${legacy}" legacy
        case "${name}:${groups}" in
            hybrid-pq:X25519MLKEM768:*) ;;
            classical-compat:*X25519MLKEM768*) fatal 'classical-compat forbids ML-KEM' ;;
            classical-compat:*) ;;
            *) fatal 'hybrid-pq must prefer X25519MLKEM768' ;;
        esac
        if test "${name}" = "${crypto_profile}"; then
            found=true
            crypto_min=${minimum}
            crypto_max=${maximum}
            crypto_groups=${groups}
            crypto_suites=${suites}
            crypto_legacy=${legacy}
        fi
    done <"${registry}"
    test "${found}" = true || fatal "unknown or unavailable crypto profile: ${crypto_profile}"
    if test "${legacy_outside}" = true; then
        crypto_min=TLSv1.2
    fi
    crypto_digest=$(sha256sum "${registry}")
    crypto_digest=${crypto_digest%% *}
    printf 'postgresql-crypto: schema=1 profile=%s digest=%s groups=%s min=%s max=%s suites=%s legacy_suites=%s legacy_outside=%s\n' \
        "${crypto_profile}" "${crypto_digest}" "${crypto_groups}" "${crypto_min}" "${crypto_max}" "${crypto_suites}" "${crypto_legacy}" "${legacy_outside}" >&2
}
