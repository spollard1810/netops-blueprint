module.exports = {
  platform: 'gitea',
  endpoint: process.env.RENOVATE_ENDPOINT,
  repositories: ['network/blueprint'],
  onboarding: false,
  requireConfig: 'required',
  allowedCommands: [],
  allowScripts: false,
  autodiscover: false,
  gitAuthor: 'Dependency Bot <renovate@localhost.invalid>',
};
