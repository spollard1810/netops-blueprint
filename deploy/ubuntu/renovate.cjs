if (!process.env.RENOVATE_REPOSITORY) throw new Error('Set RENOVATE_REPOSITORY to owner/repo');
const platform = process.env.RENOVATE_PLATFORM || 'gitea';
if (platform === 'gitea' && !process.env.RENOVATE_ENDPOINT) {
  throw new Error('Set RENOVATE_ENDPOINT to the private Gitea API URL');
}
module.exports = {
  platform,
  endpoint: process.env.RENOVATE_ENDPOINT,
  repositories: [process.env.RENOVATE_REPOSITORY],
  onboarding: false,
  requireConfig: 'required',
  allowedCommands: [],
  allowScripts: false,
  autodiscover: false,
  gitAuthor: 'Dependency Bot <renovate@localhost.invalid>',
};
