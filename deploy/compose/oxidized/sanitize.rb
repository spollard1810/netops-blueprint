#!/usr/bin/env ruby
# frozen_string_literal: true

# Strip secrets from one running configuration (stdin -> stdout) with Oxidized's own per-model secret filters,
# the ones Oxidized applies with `remove_secret: true` (maintained upstream in lib/oxidized/model/<model>.rb).
#   oxidized-sanitize <model>        model = the Oxidized model name in router.db (eos, ios, nxos, aoscx, procurve)
# EXTRA adds patterns an upstream model misses; netops.observed.leftover_secrets then refuses to publish anything
# that still looks like a secret, so a gap here stops a publish instead of leaking.
require 'oxidized'

EXTRA = {
  # EOS: per-host TACACS+/RADIUS keys (upstream only removes the global `tacacs-server key`).
  'eos' => [
    [/^((?:tacacs|radius)-server host \S+.*? key \d+) \S+/, '\\1 <secret hidden>']
  ]
}.freeze

name = ARGV.fetch(0) { abort 'usage: oxidized-sanitize <model>' }
abort "unknown model #{name}" unless name.match?(/\A[a-z0-9_]+\z/)
require "oxidized/model/#{name}"
model = ObjectSpace.each_object(Class).find do |klass|
  klass < Oxidized::Model && klass.name.to_s.split('::').last.downcase == name
end
abort "unknown model #{name}" unless model

text = $stdin.read.b
instance = model.allocate
model.cmds[:secret].each { |filter| text = instance.instance_exec(text, 'show running-config', &filter) }
EXTRA.fetch(name, []).each { |pattern, replacement| text = text.gsub(pattern, replacement) }
$stdout.write(text)
