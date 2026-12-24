#!/usr/bin/perl

# Broadcast device discovery from 10002 to 10001 on loopback so uos-discovery-client receives it
# Docker forwards published ports as unicast, which only reaches one of the 10001 listeners
# Usage: uos-discovery-forwarder [listen port] [target host:port], Kubernetes uses it as a host network relay

use strict;
use warnings;
use IO::Select;
use Socket qw(AF_INET inet_pton);
use Time::HiRes qw(time clock_gettime CLOCK_BOOTTIME);
use Fcntl qw(O_WRONLY O_CREAT O_EXCL O_RDONLY O_NOFOLLOW O_NONBLOCK :flock);
use IO::Socket::INET;

$| = 1;

# Exit on stop so the port is freed right away, PID 1 ignores signals without a handler
# The image stops with SIGRTMIN+3 (NUM37) for systemd
$SIG{TERM} = $SIG{INT} = $SIG{NUM37} = sub { exit 0 };

# Log each device at most every 10 seconds
my %last_logged;

# Only the in-container forwarder can return console replies. Keep the
# positional host relay and device announcements one-way.
my %probes = ("\x01\x00\x00\x00" => "\x01\x00", "\x02\x08\x00\x00" => "\x02\x09");
my $address = inet_pton(AF_INET, $ENV{UOS_MANAGEMENT_IP} // '');
my $port = $ENV{UOS_MANAGEMENT_PORT} // 11443;
my @networks;

sub valid_endpoint {
    return unless $address && unpack('C', $address) !~ /^(0|127)$/ && unpack('C', $address) < 224;
    return unless $port =~ /\A[1-9][0-9]{0,4}\z/ && $port <= 65535;
    return 1;
}

sub networks {
    my ($list) = @_;
    return () unless valid_endpoint();
    my @result;
    for my $cidr (split /,/, $list, -1) {
        my ($base, $bits) = $cidr =~ m{\A([0-9.]+)/([1-9]|[12][0-9]|3[0-2])\z};
        return () unless defined $bits;
        my $bytes = inet_pton(AF_INET, $base) or return ();
        my $mask = (0xffffffff << (32 - $bits)) & 0xffffffff;
        push @result, [$mask, unpack('N', $bytes) & $mask];
    }
    return @result;
}

sub allowed {
    my ($source) = @_;
    my $number = unpack('N', $source);
    return scalar grep { ($number & $_->[0]) == $_->[1] } @networks;
}

# Only a single private IPv4 default gateway on the container's eth0 is
# eligible. Never infer a proxy from a probe, an arbitrary CIDR or DNS.
sub private_gateway {
    my ($a, $b) = unpack('CC', $_[0]);
    return $a == 10 || ($a == 172 && $b >= 16 && $b <= 31) || ($a == 192 && $b == 168);
}

sub bridge_gateway {
    open my $routes, '<', '/proc/net/route' or return;
    my $gateway;
    while (<$routes>) {
        my ($dev, $dst, $via, $flags, undef, undef, undef, $mask) = split;
        next unless defined $mask && $dst eq '00000000' && $mask eq '00000000';
        return if defined $gateway || $dev ne 'eth0' || $via !~ /\A[0-9A-Fa-f]{8}\z/;
        return unless $flags =~ /\A[0-9A-Fa-f]{4,8}\z/ && (hex($flags) & 3) == 3;
        $gateway = pack('L', hex($via));
    }
    return unless defined $gateway && private_gateway($gateway);
    return $gateway;
}

my $control = $0 =~ m{(?:^|/)uos-discovery-proxy\z};
my $local = $control || !@ARGV;
my $cidrs = $ENV{UOS_DISCOVERY_CIDRS} // '';
if ($local && length($cidrs)) {
    @networks = networks($cidrs);
    warn "Invalid management endpoint or discovery CIDRs, using one-way forwarding\n" unless @networks;
}

my $marker = '/run/uos-discovery-proxy';
my $usage = "$marker-usage";
my $proxy_limit = 32;
my $opt_in = $local && ($ENV{UOS_DISCOVERY_PROXY_WINDOW} // '') eq 'true';
# Even with proxy replies off, a shared gateway is never a direct client.
my $gateway = ($opt_in || @networks) ? bridge_gateway() : undef;
my $enabled = $opt_in && defined($gateway) && valid_endpoint() &&
    (!length($cidrs) || (@networks && !allowed($gateway)));

# The timestamp belongs to this boot. Neither a wall-clock change nor
# touching the file can extend the window. Recheck it before each reply.
sub proxy_window {
    my ($require_direct) = @_;
    return unless $enabled;
    my @st = lstat($marker);
    return unless @st && -f _ && $st[4] == $> && !($st[2] & 0077) && $st[7] <= 32;
    open my $fh, '<', $marker or return;
    my $record = do { local $/; <$fh> };
    return unless defined $record && $record =~ /\A([0-9]+(?:\.[0-9]+)?)( direct)?\n\z/;
    my ($opened, $direct) = ($1, $2);
    return if $require_direct && (!$direct || !@networks);
    my $now = clock_gettime(CLOCK_BOOTTIME);
    return unless $opened <= $now && $now < $opened + 60;
    return unless (bridge_gateway() // '') eq $gateway;
    return 0 + $opened;
}

sub close_proxy {
    unlink($marker) || $!{ENOENT} or die "Cannot close discovery window: $!\n";
}

# The counter is advisory. Only report a complete record for this window
# while the forwarder holds the writer lock.
sub budget_status {
    my ($opened) = @_;
    sysopen my $fh, $usage, O_RDONLY | O_NOFOLLOW | O_NONBLOCK or return '';
    my @st = stat($fh);
    return '' unless @st && -f _ && $st[3] == 1 && $st[4] == $> && !($st[2] & 0077);
    sysread($fh, my $record, 64) or return '';
    return '' unless $record =~ /\A\Q$opened\E ([1-9][0-9]?)\n\z/ && $1 <= $proxy_limit;
    my $used = $1;
    return '' if flock($fh, LOCK_SH | LOCK_NB) || !$!{EWOULDBLOCK};
    return " ($used/$proxy_limit probes used)";
}

if ($control) {
    my $direct = @ARGV == 2 && $ARGV[0] eq 'open' && $ARGV[1] eq '--direct';
    die "Usage: uos-discovery-proxy open [--direct] | status | close\n"
        unless $direct || (@ARGV == 1 && $ARGV[0] =~ /\A(?:open|status|close)\z/);
    if ($ARGV[0] eq 'close') {
        close_proxy();
        print "closed\n";
        exit;
    }
    die "Requires UOS_DISCOVERY_PROXY_WINDOW=true, a valid management endpoint, and one private eth0 gateway outside the trusted CIDRs\n"
        unless $enabled;
    die "--direct requires explicit trusted UOS_DISCOVERY_CIDRS\n" if $direct && !@networks;
    my $opened = proxy_window();
    die "Close the current window before changing discovery mode\n"
        if $ARGV[0] eq 'open' && defined($opened) && !!$direct != defined(proxy_window(1));
    if ($ARGV[0] eq 'open' && !defined $opened) {
        close_proxy();
        sysopen my $fh, $marker, O_WRONLY | O_CREAT | O_EXCL, 0600 or die "Cannot open window: $!\n";
        $opened = clock_gettime(CLOCK_BOOTTIME);
        my $mode = $direct ? ' direct' : '';
        print {$fh} "$opened$mode\n" or die "Cannot write window: $!\n";
        close $fh or die "Cannot save window: $!\n";
        warn "Any client forwarded by the shared gateway may discover this console for 60 seconds.\n";
    }
    if (defined $opened) {
        printf "open via %s (%.1f seconds left)%s%s\n", inet_ntoa($gateway),
            $opened + 60 - clock_gettime(CLOCK_BOOTTIME),
            defined(proxy_window(1)) ? ' with trusted direct replies' : '',
            $ARGV[0] eq 'status' ? budget_status($opened) : '';
    } else {
        print "closed\n";
    }
    exit;
}

my $listen_port = $ARGV[0] // 10002;
my ($target_host, $target_port) = split /:/, ($ARGV[1] // '127.255.255.255:10001');

my $target_addr = inet_aton($target_host) or die "Unable to resolve $target_host\n";
my $target = sockaddr_in($target_port, $target_addr);

my $in = IO::Socket::INET->new(Proto => 'udp', LocalAddr => '0.0.0.0', LocalPort => $listen_port, ReuseAddr => 1)
    or die "Unable to listen on udp $listen_port: $!\n";
my $out = IO::Socket::INET->new(Proto => 'udp', Broadcast => 1)
    or die "Unable to open broadcast socket: $!\n";

# The forwarder never inherits a proxy window after a restart.
close_proxy() if $opt_in;
sub open_counter {
    unlink($usage) || $!{ENOENT} or return;
    sysopen my $fh, $usage, O_WRONLY | O_CREAT | O_EXCL, 0600 or return;
    flock($fh, LOCK_EX | LOCK_NB) or return;
    return $fh;
}
my $counter = $enabled ? open_counter() : undef;
warn "Proxy discovery unavailable, check bridge and management settings\n" if $opt_in && !$enabled;
print "Forwarding discovery from udp $listen_port to $target_host:$target_port\n";

sub strict_window {
    my ($pending) = @_;
    return unless defined $gateway;
    sysopen my $fh, '/run/uos-discovery-window', O_RDONLY | O_NOFOLLOW | O_NONBLOCK or return;
    my @st = stat($fh);
    return unless @st && -f _;
    my $now = time;
    return unless $st[9] <= $now && $now < $st[9] + 300;
    # Keep the inode open until the reply so a replacement starts a new window.
    if (defined $pending) {
        my @prev = stat($pending);
        return unless @prev && $prev[0] == $st[0] && $prev[1] == $st[1];
    }
    return unless (bridge_gateway() // '') eq $gateway;
    return $fh;
}

# Parse type/length/value fields. Reject unknown layouts instead of sending
# a partial rewrite, preserving the MAC and unrelated metadata byte for byte.
sub console_reply {
    my ($packet, $expected) = @_;
    return unless length($packet) > 4 && substr($packet, 0, 2) eq $expected;
    return unless unpack('n', substr($packet, 2, 2)) == length($packet) - 4;
    my ($model, $ips, $https) = (0, 0, 0);
    for (my $i = 4; $i < length($packet);) {
        return if $i + 3 > length($packet);
        my ($type, $size) = unpack('Cn', substr($packet, $i, 3));
        $i += 3;
        return if $i + $size > length($packet);
        if ($type == 0x0c || $type == 0x15) {
            $model = 1 if substr($packet, $i, $size) eq 'UOSSERVER';
        } elsif ($type == 0x02 || $type == 0x2f) {
            return unless $size == 10;
            substr($packet, $i + 6, 4) = $address;
            ++$ips;
        } elsif ($type == 0x0f) {
            return unless $size == 4 && substr($packet, $i, 4) eq pack('nn', 1, 443);
            substr($packet, $i + 2, 2) = pack('n', $port);
            ++$https;
        }
        $i += $size;
    }
    return unless $model && $ips && $https == 1;
    return $packet;
}

my $select = IO::Select->new($in, $out);
my %pending;
my ($second, $count) = (0, 0);

# Bound the entire proxy window regardless of client count or source ports.
my ($generation, $used, @recent);
sub proxy_budget {
    my ($opened) = @_;
    my $now = clock_gettime(CLOCK_BOOTTIME);
    if (!defined $generation || $generation != $opened) {
        ($generation, $used) = ($opened, 0);
    }
    shift @recent while @recent && $recent[0] <= $now - 1;
    return if $used >= $proxy_limit || @recent >= 8;
    push @recent, $now;
    ++$used;
    # One short write per admission. Release the lock on any failure so
    # status cannot report a stale count. Never read this file for admission.
    if ($counter) {
        my $record = "$opened $used\n";
        local $SIG{XFSZ} = 'IGNORE';
        undef $counter unless truncate($counter, 0) && sysseek($counter, 0, 0)
            && (syswrite($counter, $record) // 0) == length($record);
    }
    return 1;
}

sub forward {
    my $sender = $in->recv(my $packet, 2048) or return;
    my ($source_port, $source) = sockaddr_in($sender);
    my ($proxy, $strict);
    if ($source_port && exists $probes{$packet}) {
        if (defined $gateway && $source eq $gateway) {
            $proxy = proxy_window();
        } elsif (@networks && allowed($source)) {
            $strict = strict_window();
            # A client that probes the published IP first can get a reply
            # on port 10001 even if Docker remaps its later broadcast reply.
            $proxy = proxy_window(1) unless $strict;
        }
    }
    if (defined $proxy || $strict) {
        return if defined $proxy && !proxy_budget($proxy);
        # Limit outstanding sockets and bound the number of replies per second.
        my $now = time;
        ($second, $count) = (int($now), 0) if int($now) != $second;
        return if ++$count > 24 || keys(%pending) >= 32;
        my $socket = IO::Socket::INET->new(Proto => 'udp', LocalAddr => '127.0.0.1',
            LocalPort => 0, Broadcast => 1) or return;
        $socket->send($packet, 0, $target) or return;
        $select->add($socket);
        $pending{fileno($socket)} = {
            socket => $socket, peer => $sender, expected => $probes{$packet},
            strict => $strict, proxy => $proxy,
            direct => defined($proxy) && $source ne $gateway, expires => $now + 1
        };
        return;
    }
    $out->send($packet, 0, $target);
    my $ip = inet_ntoa((sockaddr_in($sender))[1]);

    # Fields after the 4 byte header: type (1 byte), length (2 bytes), value
    my %fields;
    my $offset = 4;
    while ($offset + 3 <= length $packet) {
        my ($type, $length) = unpack 'Cn', substr($packet, $offset, 3);
        last if $offset + 3 + $length > length $packet;
        $fields{$type} //= substr($packet, $offset + 3, $length);
        $offset += 3 + $length;
    }
    my $mac = length($fields{0x01} // '') == 6 ? join(':', unpack '(H2)6', $fields{0x01}) : 'unknown';
    my $name = $fields{0x0B} // 'unknown';
    my $model = $fields{0x14} // $fields{0x0C} // 'unknown';

    my $now = int(time);
    if (($last_logged{"$ip $mac"} // 0) <= $now - 10) {
        $last_logged{"$ip $mac"} = $now;
        print "Forwarded discovery from $ip: $name ($model, $mac)\n";
    }
}

while (1) {
    for my $socket ($select->can_read(keys(%pending) ? 0.1 : 1)) {
        if ($socket == $in) {
            forward();
            next;
        }
        my $peer = $socket->recv(my $packet, 65535) or next;
        next if $socket == $out; # Drain replies to one-way broadcasts.
        my $request = $pending{fileno($socket)} or next;
        my ($port, $ip) = sockaddr_in($peer);
        next unless $port == $target_port && unpack('C', $ip) == 127;
        next if time >= $request->{expires};
        if (defined $request->{proxy}) {
            my $active = proxy_window($request->{direct});
            next unless defined $active && $active == $request->{proxy};
        } else {
            next unless strict_window($request->{strict});
        }
        my $reply = console_reply($packet, $request->{expected});
        next unless defined $reply;
        $in->send($reply, 0, $request->{peer});
        $request->{expires} = 0;
    }
    for my $fd (keys %pending) {
        next if $pending{$fd}{expires} > time;
        $select->remove($pending{$fd}{socket});
        delete $pending{$fd};
    }
}
