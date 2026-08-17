const fs = require("fs");

const databaseName = process.env.MAS_MONGO_DATABASE || "intent_platform";
const replicaSetName = process.env.MAS_MONGO_REPLICA_SET || "rs0";
const manifestPath = process.env.MAS_MONGO_INDEX_MANIFEST
  || "/opt/mas-mongo/index-manifest.json";
const manifest = JSON.parse(fs.readFileSync(manifestPath, "utf8"));

const hello = db.adminCommand({ hello: 1 });
if (hello.ok !== 1 || hello.isWritablePrimary !== true) {
  throw new Error(`MongoDB is not a writable primary: ${JSON.stringify(hello)}`);
}
if (hello.setName !== replicaSetName) {
  throw new Error(`Replica set is '${hello.setName}', expected '${replicaSetName}'.`);
}

const targetDatabase = db.getSiblingDB(databaseName);
const availableCollections = new Set(targetDatabase.getCollectionNames());

for (const [collectionName, expectedSpecs] of Object.entries(manifest)) {
  if (!availableCollections.has(collectionName)) {
    throw new Error(`Required collection '${collectionName}' is missing.`);
  }

  const actualIndexes = targetDatabase.getCollection(collectionName).getIndexes();
  const actualByName = new Map(actualIndexes.map((index) => [index.name, index]));
  for (const spec of expectedSpecs) {
    const actual = actualByName.get(spec.options.name);
    if (!actual) {
      throw new Error(`Required index '${collectionName}.${spec.options.name}' is missing.`);
    }
    if (JSON.stringify(actual.key) !== JSON.stringify(spec.key)) {
      throw new Error(`Index key drift for '${collectionName}.${spec.options.name}'.`);
    }
    if (Boolean(actual.unique) !== Boolean(spec.options.unique)) {
      throw new Error(`Index uniqueness drift for '${collectionName}.${spec.options.name}'.`);
    }
    if (
      Object.hasOwn(spec.options, "expireAfterSeconds")
      && Number(actual.expireAfterSeconds) !== Number(spec.options.expireAfterSeconds)
    ) {
      throw new Error(`Index TTL drift for '${collectionName}.${spec.options.name}'.`);
    }
  }
}

const smokeIdempotencyKey = `replica-transaction-${new ObjectId().toString()}`;
const session = db.getMongo().startSession({ causalConsistency: true });
try {
  const sessionDatabase = session.getDatabase(databaseName);
  const smokeCollection = sessionDatabase.getCollection("idempotency_records");
  session.startTransaction({
    readConcern: { level: "snapshot" },
    writeConcern: { w: "majority" },
  });
  smokeCollection.insertOne({
    tenant_id: "__mongo_smoke__",
    idempotency_key: smokeIdempotencyKey,
    expires_at: new Date(Date.now() + 60_000),
  });
  const inserted = smokeCollection.findOne({
    tenant_id: "__mongo_smoke__",
    idempotency_key: smokeIdempotencyKey,
  });
  if (!inserted) {
    throw new Error("Transaction smoke write was not visible inside its session.");
  }
  smokeCollection.deleteOne({
    tenant_id: "__mongo_smoke__",
    idempotency_key: smokeIdempotencyKey,
  });
  session.commitTransaction();
} catch (error) {
  try {
    session.abortTransaction();
  } catch (_) {
    // The transaction may already have committed or aborted. Preserve the root failure.
  }
  throw error;
} finally {
  session.endSession();
}

if (targetDatabase.getCollection("idempotency_records").findOne({
  tenant_id: "__mongo_smoke__",
  idempotency_key: smokeIdempotencyKey,
})) {
  throw new Error("Transaction smoke record was not removed atomically.");
}

print(JSON.stringify({
  database: databaseName,
  replica_set: replicaSetName,
  state: "writable-primary",
  transaction: "committed",
  collections: Object.keys(manifest).length,
  status: "ok",
}));
