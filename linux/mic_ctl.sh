#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C
umask 077

runtime="/tmp/phone_webmic-$UID"
if ! mkdir -m 700 -- "$runtime" 2>/dev/null; then
    if [[ ! -d "$runtime" || -L "$runtime" || ! -O "$runtime" ||
        $(stat -c '%a' -- "$runtime") != 700 ]]; then
        echo "Unsafe microphone state directory: $runtime" >&2
        exit 1
    fi
fi
pactl() {
    timeout 3s pactl "$@"
}

state="$runtime/phone_webmic.state"
owner=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
exec 9>"$runtime/audio.lock"
flock --exclusive 9

# Match module arguments as well as IDs, which the audio server can reuse.
owned_modules() {
    awk -F '\t' -v kind="$1" -v arg="$2" '
        $2 == kind && (" " $3 " ") ~ (" " arg " ") { print $1 }
    ' <<< "$modules"
}

record_state() {
    local temporary
    temporary=$(mktemp "$runtime/.state.XXXXXX")
    printf '%s\n' "$previous" "${sink:-}" "${source:-}" "$owner" > "$temporary"
    mv -- "$temporary" "$state"
}

stop_mic() {
    local previous='' modules source_ids sink_ids id
    local failed=0
    if [[ ${1:-} == unattended && ( ! -f "$state" || $(sed -n '4p' "$state") != "$owner" ) ]]; then
        return 0
    fi
    if [[ -f "$state" ]]; then
        IFS= read -r previous < "$state" || true
    fi
    modules=$(pactl list short modules) || return 1
    source_ids=$(owned_modules module-remap-source source_name=PhoneWebMic)
    sink_ids=$(owned_modules module-null-sink sink_name=PhoneWebMicSink)
    if [[ -n "$source_ids$sink_ids" ]]; then
        if [[ ! -f "$state" || $(sed -n '4p' "$state") != "$owner" ]]; then
            if [[ ${1:-} == unattended ]]; then
                return 0
            fi
            echo "PhoneWebMic is owned by another installation. Stop it there first." >&2
            return 1
        fi
    fi

    if [[ -n "$previous" && "$previous" != PhoneWebMic &&
        $(pactl get-default-source) == PhoneWebMic ]] &&
        pactl list short sources | awk -F '\t' -v source="$previous" '
            $2 == source { found = 1 } END { exit !found }
        '; then
        pactl set-default-source "$previous" || failed=1
    fi

    # Recorded IDs are used if still present. Reserved names also identify
    # stale modules left between an audio-server reply and the state write.
    if [[ -f "$state" ]]; then
        local saved_source saved_sink
        saved_source=$(sed -n '3p' "$state")
        saved_sink=$(sed -n '2p' "$state")
        if [[ -n "$saved_source" ]] && grep -Fxq "$saved_source" <<< "$source_ids"; then
            pactl unload-module "$saved_source" || failed=1
            source_ids=$(grep -Fxv "$saved_source" <<< "$source_ids" || true)
        fi
        if [[ -n "$saved_sink" ]] && grep -Fxq "$saved_sink" <<< "$sink_ids"; then
            sink_ids=$(grep -Fxv "$saved_sink" <<< "$sink_ids" || true)
        else
            saved_sink=''
        fi
    else
        local saved_sink=''
    fi
    for id in $source_ids $saved_sink $sink_ids; do
        pactl unload-module "$id" || failed=1
    done
    if (( failed )); then
        return 1
    fi
    rm -f -- "$state"
}

case "${1:-}" in
    start)
        stop_mic
        previous=$(pactl get-default-source 2>/dev/null || true)
        record_state
        trap 'result=$?; if (( result )); then stop_mic || true; fi' EXIT
        trap 'exit 130' INT
        trap 'exit 143' TERM
        sink=$(pactl load-module module-null-sink sink_name=PhoneWebMicSink \
            sink_properties=device.description=Phone_WebMic_Sink rate=48000 channels=1 channel_map=mono)
        record_state
        source=$(pactl load-module module-remap-source master=PhoneWebMicSink.monitor \
            source_name=PhoneWebMic source_properties=device.description=Phone_WebMic \
            rate=48000 channels=1 channel_map=mono master_channel_map=mono remix=no)
        record_state
        pactl set-source-mute PhoneWebMic 0
        pactl set-default-source PhoneWebMic
        ;;
    stop) stop_mic ;;
    stop-owned) stop_mic unattended ;;
    mute) pactl set-source-mute PhoneWebMic 1 ;;
    unmute) pactl set-source-mute PhoneWebMic 0 ;;
    status)
        sources=$(pactl list short sources)
        if ! awk -F '\t' '$2 == "PhoneWebMic" { print; found = 1 } END { exit !found }' <<< "$sources"; then
            echo "Phone mic stopped"
            exit 1
        fi
        pactl get-source-mute PhoneWebMic
        ;;
    *) echo "Usage: $0 {start|stop|mute|unmute|status}" >&2; exit 2 ;;
esac
