BIN=$1
mk(){ pactl load-module module-null-sink sink_name=$1 >/dev/null; }
mk Arctis_Game; mk Arctis_Media; mk discord_capture; mk hw
pw-link(){ command pw-link "$@"; }
( exec -a game pw-cat -p --raw --target Arctis_Game -P '{node.name=game}' /dev/zero ) >/dev/null 2>&1 &
( pw-cat -p --raw --target Arctis_Media -P '{node.name=music}' /dev/zero ) >/dev/null 2>&1 &
sleep 1
$BIN 2>/tmp/guard.log & G=$!
sleep 1
share(){ for n in game music; do for c in FL FR; do pw-link $n:output_$c discord_capture:playback_$c 2>/dev/null; done; done; }
left(){ pw-link -l discord_capture | grep -oE '\|<- .*' | sort | tr '\n' ' '; }
echo "ports: $(pw-link -o | grep -E '^(game|music)' | tr '\n' ' ')"
share; echo "t0:   $(left)"; for i in 1 2 3 4 5 6 7 8 9 10; do sleep .05; l=$(left); case "$l" in *music*) ;; *) echo "cut after ~$((i*50))ms"; break;; esac; done
sleep .5; echo "after: $(left)"
echo '{"enabled": true, "channels": ["media"]}' > ~/.config/arctis_manager/stream_guard.json; sleep 5.5; share; sleep .6; echo "media: $(left)"
kill -TERM $G; wait $G; echo "exit=$? pid=$(ls ~/.config/arctis_manager/)"; cat /tmp/guard.log
