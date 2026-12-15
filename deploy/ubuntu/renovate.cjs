if (!process.env.RENOVATE_REPOSITORY) throw new Error('Set RENOVATE_REPOSITORY to owner/repo');
module.exports = {
  platform: process.env.RENOVATE_PLATFORM || 'github',
  endpoint: process.env.RENOVATE_ENDPOINT,
  repositories: [process.env.RENOVATE_REPOSITORY],
  onboarding: false,
  requireConfig: 'required',
  allowedCommands: [],
  allowScripts: false,
  autodiscover: false,
  gitAuthor: 'Dependency Bot <renovate@localhost.invalid>',
};
