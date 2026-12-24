# frozen_string_literal: true

require 'open3'

module Oxidized
  # Asks Arista CloudVision for a switch instead of logging in to it (connectors/cloudvision).
  class CloudVision < Input
    class NotRead < OxidizedError; end

    def self.rescue_fail
      super.merge(NotRead => :warn)
    end

    def connect(node)
      @node = node
    end

    def cmd(program)
      text, problem, status = Open3.capture3(program, @node.name)
      raise NotRead, problem.strip unless status.success?

      text
    end

    private

    def disconnect; end
  end
end
