// Only the replay driver, via docker exec, can submit the synthetic event.
module.exports = {
  uiHost: '127.0.0.1',
  httpAdminRoot: false,
  telemetry: { enabled: false },
  functionExternalModules: false,
  httpRequestTimeout: 10000,
};
