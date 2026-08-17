const replicaSetName = process.env.MAS_MONGO_REPLICA_SET || "rs0";
const replicaHost = process.env.MAS_MONGO_REPLICA_HOST || "mongo:27017";

function replicaStatus() {
  try {
    return db.adminCommand({ replSetGetStatus: 1 });
  } catch (error) {
    if (error.code === 94 || error.codeName === "NotYetInitialized") {
      return { ok: 0, code: 94, codeName: "NotYetInitialized" };
    }
    throw error;
  }
}

const initialStatus = replicaStatus();
if (initialStatus.ok === 1) {
  const configResult = db.adminCommand({ replSetGetConfig: 1 });
  if (configResult.ok !== 1 || !configResult.config) {
    throw new Error(`Could not read replica-set config: ${JSON.stringify(configResult)}`);
  }
  const currentConfig = configResult.config;
  const configuredMembers = currentConfig.members.map((member) => member.host);

  if (currentConfig._id !== replicaSetName) {
    throw new Error(
      `MongoDB already belongs to replica set '${currentConfig._id}', expected '${replicaSetName}'.`,
    );
  }
  if (configuredMembers.length !== 1 || configuredMembers[0] !== replicaHost) {
    throw new Error(
      `Replica set member drift: expected only '${replicaHost}', found '${configuredMembers.join(", ")}'.`,
    );
  }

  print(`Replica set '${replicaSetName}' is already configured.`);
} else if (initialStatus.code === 94 || initialStatus.codeName === "NotYetInitialized") {
  const result = db.adminCommand({
    replSetInitiate: {
      _id: replicaSetName,
      members: [{ _id: 0, host: replicaHost, priority: 1 }],
    },
  });
  if (result.ok !== 1) {
    throw new Error(`Could not initiate replica set: ${JSON.stringify(result)}`);
  }
  print(`Replica set '${replicaSetName}' initiated with '${replicaHost}'.`);
} else {
  throw new Error(`Unexpected replica-set status: ${JSON.stringify(initialStatus)}`);
}

for (let attempt = 1; attempt <= 60; attempt += 1) {
  const hello = db.adminCommand({ hello: 1 });
  if (hello.ok === 1 && hello.isWritablePrimary === true) {
    print(`Replica set '${replicaSetName}' is writable.`);
    quit(0);
  }
  sleep(1000);
}

throw new Error(`Replica set '${replicaSetName}' did not elect a primary within 60 seconds.`);
