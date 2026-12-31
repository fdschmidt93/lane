# A real ssh hop to this same computer, with a throwaway key; needs openssh, on Linux also bwrap. In a window of the desk: bash /opt/tools/desk/hop.sh
# Behind it start tmux or herdr, and lane in there, to see what of keys, mouse and clipboard comes through. Run it again after a lost connection.
here=$PWD; cd ~
if [ ! -f hk ]; then  # the first time; what a terminal tells its programs stays here, as with a real connection
    export -p | grep -vE "SSH_|TMUX|HERDR|OLDPWD|SHLVL|DISPLAY|KITTY|COLORTERM|TERM=|TERMINFO|DBUS" > env.sh; echo "PS1='remote\$ '; HISTFILE=; cd '$here'" >> env.sh
    ssh-keygen -q -t ed25519 -N "" -f hk; ssh-keygen -q -t ed25519 -N "" -f uk; cp uk.pub ak
    sshd=(); if [ "$(uname)" = Linux ]; then  # sshd would give the terminal to the group tty, which the wall does not know
        grep -v '^tty:' /etc/group > group; echo "$(id -gn):x:$(id -g):" >> group
        sshd=(bwrap --dev-bind / / --ro-bind ~/group /etc/group)
    fi
    "${sshd[@]}" "$(PATH=$PATH:/usr/sbin command -v sshd)" -f /dev/null -h ~/hk -p 2222 -o ListenAddress=127.0.0.1 -o AuthorizedKeysFile="$HOME/ak" -o StrictModes=no -o UsePAM=no -o PidFile=none -E ~/sshd.log
    until (: < /dev/tcp/127.0.0.1/2222) 2> /dev/null; do sleep 0.1; done
fi
exec ssh -tt -F /dev/null -i ~/uk -p 2222 -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR "$(id -un)@127.0.0.1" "exec bash --rcfile $HOME/env.sh -i"
