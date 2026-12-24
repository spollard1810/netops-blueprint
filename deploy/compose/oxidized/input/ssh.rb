# frozen_string_literal: true

require 'oxidized/input/ssh'

module Oxidized
  # Oxidized's own SSH input, with a brake: a wrong or expired password must not lock the account in TACACS+ or RADIUS.
  # - A refused login is not tried again on that switch until its next turn (`retries` is for lost connections).
  # - Until a switch accepts the login, switches are tried one at a time.
  # - After LIMIT refusals without a success in between, nothing is tried for PAUSE seconds, then one switch, and so on.
  #   One accepted login ends that, so an outage of the login server needs nobody. Meanwhile FILE says why, and the
  #   health page reports it (tools/setup/upkeep.py). A new login restarts the container, which starts from zero.
  class SSH
    module Brake
      LIMIT = 5
      PAUSE = 3600
      FILE = File.join(Dir.home, 'login-refused')

      class << self
        attr_accessor :accepted, :refused, :last
        attr_reader :turn
      end
      @turn = Mutex.new
      @refused = []

      def connect(node)
        return attempt(node) { super } if Brake.accepted

        Brake.turn.synchronize do
          if Brake.refused.size >= LIMIT && Process.clock_gettime(Process::CLOCK_MONOTONIC) - Brake.last < PAUSE
            node.retry = Oxidized.config.retries
            raise Net::SSH::AuthenticationFailed, 'not tried: other switches refused this login'
          end
          attempt(node) { super }
        end
      end

      private

      def attempt(node)
        result = yield
        Brake.accepted = true
        unless Brake.refused.empty?
          Brake.refused = []
          FileUtils.rm_f(FILE)
        end
        result
      rescue Net::SSH::AuthenticationFailed
        node.retry = Oxidized.config.retries
        Brake.accepted = false
        Brake.last = Process.clock_gettime(Process::CLOCK_MONOTONIC)
        Brake.refused += [node.name]
        File.write(FILE, Brake.refused.uniq.first(LIMIT).join(', ')) if Brake.refused.size >= LIMIT
        raise
      end
    end
    prepend Brake
  end
end
