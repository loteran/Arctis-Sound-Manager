#!/bin/bash
# Inside tools/sandbox.sh, with IN=<dir> holding cfg/{arctis_manager,pipewire},
# hrir/ and <build>/asm-*: runs the background services of one build on a copy
# of a real configuration, with a real filter-chain behind a stand-in for
# systemctl, and prints what the graph and the D-Bus API end up as.
#   IN=dir tools/sandbox.sh tools/app-e2e.sh <build>
b=/tmp/in/$1; cd ~
mkdir -p .local/share .config bin; cp -r /tmp/in/cfg/* .config/; cp -r /tmp/in/hrir .local/share/pipewire
printf 'generic_device_mode: true\ngeneric_output_device: hw\n' >> .config/arctis_manager/settings/general_settings.yaml
cat > bin/systemctl <<'X'
#!/bin/bash
echo "$*" >> /tmp/systemctl.log
v=$2; case "$*" in *filter-chain*) ;; *) case $v in is-active) echo inactive; exit 3;; esac; exit 0;; esac
stop(){ pkill -f '^pipewire -c filter-chain.con[f]'; while pgrep -f '^pipewire -c filter-chain.con[f]' >/dev/null; do sleep .05; done; }
case $v in
 start) pgrep -f '^pipewire -c filter-chain.con[f]' >/dev/null || setsid pipewire -c filter-chain.conf >>/tmp/fc.log 2>&1 </dev/null & ;;
 restart|try-restart) stop; setsid pipewire -c filter-chain.conf >>/tmp/fc.log 2>&1 </dev/null & ;;
 stop) stop ;;
 is-active) pgrep -f '^pipewire -c filter-chain.con[f]' >/dev/null && echo active || { echo inactive; exit 3; } ;;
 show) echo NRestarts=0 ;;
esac
exit 0
X
chmod +x bin/systemctl; export PATH=$HOME/bin:$PATH
mk(){ pactl load-module module-null-sink sink_name=$1 "$2" >/dev/null; }
mk hw; mk hw2
systemctl --user start filter-chain.service; sleep 1
$b/asm-daemon >/tmp/daemon.log 2>&1 & D=$!
sleep 5
$b/asm-router >/tmp/router.log 2>&1 & R=$!
$b/asm-stream-guard >/tmp/guard.log 2>&1 & G=$!
play(){ (PULSE_PROP="application.name=$1 application.process.binary=$1" ffmpeg -loglevel error -f lavfi -i "sine=$2" -f pulse -name "$1" x) & }
play Spotify 440; play cs2 550; play Discord 660
sleep 8
graph(){ echo "== $1"; pactl list sinks short | awk '{print $2,$4,$5}' | sort | grep -v "^hw" ; echo "default $(pactl get-default-sink)"
 pw-link -l | awk '/^[^ ]/{o=$1;next} /\|->/{print o" -> "$2}' | sort; pactl --format=json list sink-inputs | python3 -c '
import json,sys,subprocess
s={int(l.split("\t")[0]):l.split("\t")[1] for l in subprocess.run(["pactl","list","sinks","short"],capture_output=True,text=True).stdout.splitlines()}
for i in sorted(json.load(sys.stdin),key=lambda i:str(i["properties"].get("application.name"))+i["properties"].get("node.name","")): print("stream",i["properties"].get("application.name"),i["properties"].get("node.name"),"->",s.get(i["sink"]),[v["value_percent"] for v in i["volume"].values()],i["mute"])'; }
graph settled
if [ -n "$MEASURE" ]; then
 cpu(){ awk '{print $14+$15+$16+$17}' /proc/$1/stat; }
 a=($(cpu $D) $(cpu $R) $(cpu $G)); sleep $MEASURE; z=($(cpu $D) $(cpu $R) $(cpu $G)); i=0
 for p in $D $R $G; do echo "cpu $(tr '\0' ' ' </proc/$p/cmdline) $(( ${z[i]}-${a[i]} )) ticks in ${MEASURE}s, rss $(awk '/VmRSS/{print $2}' /proc/$p/status) kB"; i=$((i+1)); done
fi
$b/asm-cli volume media 40 >/dev/null 2>&1; pactl set-default-sink hw2; sleep 7; graph "after volume and default change"
systemctl --user restart filter-chain.service; sleep 9; graph "after a filter-chain restart"
kill -TERM $R $G; t=$(date +%s%N); kill -TERM $D; wait $D; echo "daemon exit $? in $(( ($(date +%s%N)-t)/1000000 )) ms"; wait $R; echo "router $?"; wait $G; echo "guard $?"; sleep .5; graph stopped
echo "== configs changed"; diff -r /tmp/in/cfg/pipewire .config/pipewire; diff -r /tmp/in/cfg/arctis_manager .config/arctis_manager
echo "== systemctl"; grep -v is-active /tmp/systemctl.log | sort | uniq -c
echo "== logs"; for l in daemon router guard; do echo "-- $l"; grep -iE "warn|error|panic" /tmp/$l.log | head -20; done; echo "-- fc"; sort /tmp/fc.log | uniq -c | head
