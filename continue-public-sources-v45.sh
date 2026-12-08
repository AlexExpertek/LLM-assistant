#!/usr/bin/env bash
set -euo pipefail
cd /home/stdadmin/LLM-assistant/tender-ai-platform-v6.2
test -f install-tender-sources-v45.py

{
    failed=0
    for path in \
      '/CoreApl/core_ext.js?V=20240131T2216536280' \
      '/js/ModelScript/Transneft/AplScript/AplRedirectNoAuthUsers.js'
    do
        printf '\nPUBLIC_SCRIPT: %s\n' "$path"
        if ! curl -fsS --proto '=https' --connect-timeout 10 \
            --max-time 45 --max-filesize 200000 \
            --write-out '\nHTTP_STATUS: %{http_code}\n' \
            "https://utp.sberbank-ast.ru${path}"
        then
            printf 'PUBLIC_SCRIPT_READ_FAILED: %s\n' "$path"
            failed=1
        fi
    done

    for source in tmk etp_mir spetstender region torgi82 alfalot vladzakupki zakupki21
    do
        printf '\nSOURCE_STAGE: %s\n' "$source"
        if ! python3 install-tender-sources-v45.py --run-stage-validation "$source"
        then
            printf 'SOURCE_STAGE_COMMAND_FAILED: %s\n' "$source"
            failed=1
        fi
    done

    if ! python3 install-tender-sources-v45.py --stage-validation-status
    then
        printf 'STAGE_STATUS_COMMAND_FAILED\n'
        failed=1
    fi
    printf '\nCOMMAND_FAILURES_PRESENT: %s\n' "$failed"
    exit "$failed"
} 2>&1 | tee public-next-stage.log
