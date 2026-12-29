# Synthetic polls in the empty guest only. Use Netdisco's own learning and archival logic.
use strict;
use warnings;
use App::Netdisco;
use Dancer ':script';
use Dancer::Plugin::DBIC 'schema';
use App::Netdisco::Worker::Plugin::Macsuck::Nodes ();

die "Not the feedback source" unless $ENV{NETDISCO_DB_HOST} eq 'sightings-db'
    && $ENV{NETDISCO_DB_NAME} eq 'feedback_nd';
my $case = shift;
my $db = schema('netdisco');
my $devices = $db->resultset('Device');
my $ip = '192.0.2.42';
my $mac = '02:00:00:00:01:01';
my $port = 'GigabitEthernet1/0/24';
my $other = 'GigabitEthernet1/0/23';
if ($case eq 'initial') {
    die "Not an empty source" if $devices->count || $db->resultset('Node')->count;
    $devices->create({ip => $ip, name => 'lab-switch', serial => 'LAB-42', is_pseudo => 1});
}
my $switch = $devices->find($ip);
die "Unexpected inventory" unless $devices->count == 1 && $switch->is_pseudo && $switch->serial eq 'LAB-42';
$db->txn_do(sub {
    my $stamp = $case eq 'stale' ? "LOCALTIMESTAMP - interval '2 hours'" : 'LOCALTIMESTAMP';
    $switch->update({last_macsuck => \$stamp});
    return if $case eq 'missing';
    my $where = $case eq 'moved' ? $other : $port;
    my $vlan = $case eq 'changed' ? 130 : 110;
    App::Netdisco::Worker::Plugin::Macsuck::Nodes::store_node($ip, $vlan, $where, $mac, $stamp);
    if ($case eq 'ambiguous') {
        App::Netdisco::Worker::Plugin::Macsuck::Nodes::store_node($ip, 130, $other, $mac, $stamp);
    }
});
