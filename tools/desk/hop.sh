# A real ssh hop to this same computer, with a throwaway key; needs openssh and bwrap. In a window of the desk: bash /opt/tools/desk/hop.sh
# Behind it start tmux or herdr, and lane in there, to see what of keys, mouse and clipboard comes through.
cd ~; here=$OLDPWD; export -p | grep -v "SSH_\|TMUX\|HERDR\|OLDPWD\|SHLVL" > env.sh; echo "PS1='remote\$ '; cd '$here'; export PATH=$PATH" >> env.sh
[ -f hk ] || { ssh-keygen -q -t ed25519 -N "" -f hk; ssh-keygen -q -t ed25519 -N "" -f uk; cp uk.pub ak; }
grep -v '^tty:' /etc/group > group; echo "$(id -gn):x:$(id -g):" >> group  # sshd would give the terminal to the group tty, which the wall does not know
bwrap --dev-bind / / --ro-bind ~/group /etc/group /usr/bin/sshd -D -f /dev/null -h ~/hk -p 2222 -o ListenAddress=127.0.0.1 -o AuthorizedKeysFile=$HOME/ak -o StrictModes=no -o UsePAM=no -o PidFile=none -E ~/sshd.log 2>/dev/null &
sleep 1
exec ssh -tt -F /dev/null -i ~/uk -p 2222 -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR "$(id -un)@127.0.0.1" "exec bash --rcfile $HOME/env.sh -i"
