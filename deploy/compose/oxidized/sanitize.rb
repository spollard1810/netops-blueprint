#!/usr/bin/env ruby
# frozen_string_literal: true

# Strip secrets from one running configuration (stdin -> stdout) with Oxidized's own per-model secret filters,
# the ones Oxidized applies with `remove_secret: true` (maintained upstream in lib/oxidized/model/<model>.rb).
#   oxidized-sanitize <model>        model = the Oxidized model name in router.db (eos, ios, nxos, aoscx, procurve)
# EVERY adds, for every model, the kinds upstream knows only for some or not at all. netops.observed.leftover_secrets then
# refuses to publish anything that still looks like a secret, so a gap here stops a publish instead of leaking.
# sanitize_check.py tries both on lines of every kind when the image is built.
require 'oxidized'

# How a password may be scrambled stands before it.
KIND = /(?: +(?:\d|8a|sha512|ciphertext)(?= ))?+/
EVERY = [
  # NTP, OSPF: the number of the key and the algorithm come first. IOS writes how an NTP key is scrambled behind it.
  /\b((?:authentication|message-digest)-key +\d+ +[a-z][\w-]*#{KIND}) +(?!<)\S+/i,
  /\b(ipsec spi +\d+) +(?!<).+/i,
  /\b((?:(?:ospf|rip)(?: \d+(?:\.\d+){3})?|virtual-link .*?)(?<!-) authentication-key#{KIND}) +(?!<)\S+/i,
  /^( +authentication-key +\d) +(?!<)\S+/i,
  /\b(key-string|authentication text|nhrp authentication) +(?!<).+/i,
  /^((?:radius|tacacs)-server .*?\bkey#{KIND}) +(?!<)\S+/i,
  /^(enable (?:password|secret)(?: +level +\d+)?+#{KIND}) +(?!<)\S+/i,
  /^( *(?:ip|mpls|isis) .*?\bpassword#{KIND}) +(?!<)\S+/i,
  /\b((?:area|domain)-password#{KIND}) +(?!<)\S+/i,
  /^(?! *s?ntp (?:server|peer) )(.*?(?<![\w-])(?:(?:(?:server|shared|pre-shared)-)?key|key-octet-string|passphrase|password|secret)(?: +\h+(?= +(?:\d|8a) ))?+ +(?:\d|8a)) +(?!<|(?:key-string|encrypted-key) )\S+/i,
  /\b((?:server-private .*?\bkey|authentication mode hmac-sha\S*|cts sxp default password|test username \S+ password|encrypted-key)#{KIND}) +(?!<)\S+/i,
].freeze
STREAM = /(-(?:cv|ingest)auth=key,)(?!<)\S+/ # the key an Arista switch streams to CloudVision with
# What people write stays as it is: NetBox compares it, and "key 7 cabinet" is no password.
WRITTEN = /\A\s*(?:description|name|(?:\d+ )?remark|snmp-server (?:contact|location|chassis-id))\b/

name = ARGV.fetch(0) { abort 'usage: oxidized-sanitize <model>' }
abort "unknown model #{name}" unless name.match?(/\A[a-z0-9_]+\z/)
require "oxidized/model/#{name}"
model = ObjectSpace.each_object(Class).find do |klass|
  klass < Oxidized::Model && klass.name.to_s.split('::').last.downcase == name
end
abort "unknown model #{name}" unless model

# A banner is for people too: its lines, from the first to the one that ends it. One that does not end soon is none, or it would
# hide the rest of the configuration (as netops.sections.without_banners).
def banners(lines)
  found = []
  lines.each_with_index do |line, start|
    next if found.last&.include?(start)
    next unless (parts = line.match(/\Abanner +\S+(?: +(\S.*))?$/n))

    rest = parts[1].to_s.strip
    mark = rest.start_with?('^C') ? '^C' : rest[0]
    if mark && rest[mark.size..].include?(mark)
      found << (start..start)
      next
    end
    size = lines[start + 1, 100].to_a.index { |body| mark ? body.include?(mark) : body.strip == 'EOF' }
    found << (start..(start + 1 + size)) if size
  end
  found.flat_map(&:to_a)
end

# What somebody typed as a password, also in a command that a schedule runs, with every word behind it. What a user may do stays.
TYPED = /(?<![\w<-])((?:password|passphrase|secret)(?! +(?:encryption|encryption-key|policy|minimum|prompt|required|strength-check)\b)#{KIND}) +(?!<)\S.*?(?=(?: +(?:role|privilege|vrf) \S+(?: .*)?)?\r?$)/i
MORE = /\b((?:server-key|isakmp key|pac key)#{KIND}|run-opts(?: +\d+)?) +(?!<)\S.*?(?=(?: +address \S+(?: .*)?)?\r?$)/i

# SNMPv3 on a newer Arista: "auth sha key 7 TEXT". Upstream takes the word key for the password, and leaves the text.
SNMP_KEY = /^(\s*snmp-server user .*?\b(?:auth|priv) +[\w-]+) +key +(?:\d|8a) +(?!<)\S+/i

before = $stdin.read.b
instance = model.allocate
text = before.gsub(TYPED, '\1 <hidden>').gsub(MORE, '\1 <hidden>').gsub(/\b(ciphertext|encrypted-key|key-string(?= +")) +(?:"[^"\n]*"|(?!<)\S+)/i, '\1 <hidden>')
2.times { text = text.gsub(SNMP_KEY, '\1 <hidden>') } # auth, then priv
model.cmds[:secret].each { |filter| text = instance.instance_exec(text, 'show running-config', &filter) }
text = text.gsub(/<secret hidden>(?: +<hidden>)?|<hidden>/, '<secret hidden>')
EVERY.each { |pattern| text = text.gsub(pattern, '\1 <secret hidden>') }
text = text.gsub(%r{(\b[a-z]+://[^\s:/@]+:)(?!<)[^\s@]+(?=@)}i, '\1<secret hidden>')
text = text.gsub(STREAM, '\1<secret hidden>')
before = before.lines
after = text.lines
if before.size == after.size
  read = banners(before)
  after = before.each_with_index.map { |was, n| was.match?(WRITTEN) || read.include?(n) ? was : after[n] }
end
$stdout.write(after.join)
