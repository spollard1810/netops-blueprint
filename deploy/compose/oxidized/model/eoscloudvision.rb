# frozen_string_literal: true

# An Arista switch read through CloudVision (input/cloudvision.rb): what CloudVision knows about it in the first line, then
# its running configuration. netops.oxidized reads both.
class EOSCloudVision < Oxidized::Model
  cmd 'cloudvision-read'

  cfg :cloudvision do
    # The input this model may use; there is no session to prepare.
  end
end
