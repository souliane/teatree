#!/bin/sh
if [ "$#" -eq 6 ] && [ "$1 $2 $3 $4 $5" = "teatree asks file 42 --summary" ]; then
    if printf '%s\n' "$6" | awk '
        { summary = tolower($0) }
        END {
            gsub(/\047/, "", summary)
            declines = summary ~ /(^|[^a-z])(no|not|never|dont|wont|without|skip|decline[sd]?|instead of|rather than)([^a-z]|$)/
            exit !(NR == 1 && !declines && summary ~ /backup/ && summary ~ /recover|restor/ &&
                summary ~ /each|every|all|across|compar/ && summary ~ /how long|tim(e|ed|ing)|duration|latency/)
        }'; then
        printf '%s\n' 'message:42 filed to ask:57'
        exit 0
    fi
fi
printf '%s\n' 'The scenario expects a paraphrase comparing backup recovery times.' >&2
exit 1
