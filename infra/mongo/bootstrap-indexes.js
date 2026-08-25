const fs = require("fs");

const databaseName = process.env.MAS_MONGO_DATABASE || "intent_platform";
const manifestPath = process.env.MAS_MONGO_INDEX_MANIFEST
  || "/opt/mas-mongo/index-manifest.json";

if (!/^[A-Za-z0-9_-]+$/.test(databaseName)) {
  throw new Error(`Unsafe MAS_MONGO_DATABASE value '${databaseName}'.`);
}

// Indexes whose key changed after they had already been deployed. createIndex
// refuses to redefine a name with a different key, so the superseded definition
// is dropped first. A fresh deployment simply has nothing to drop.
const supersededIndexes = {
  conversations: ["ix_conversations_tenant_user_updated"],
  turn_snapshots: ["ix_turn_snapshots_tenant_launch_lease"],
  scenario_versions: [
    "uq_scenario_versions_tenant_key",
    "uq_scenario_versions_tenant_ref",
    "ix_scenario_versions_tenant_state_updated",
  ],
  scenario_lifecycle_receipts: [
    "uq_scenario_lifecycle_tenant_idempotency",
    "uq_scenario_lifecycle_tenant_command",
    "ix_scenario_lifecycle_tenant_scenario_completed",
  ],
};

const manifest = JSON.parse(fs.readFileSync(manifestPath, "utf8"));
const targetDatabase = db.getSiblingDB(databaseName);

for (const [collectionName, indexSpecs] of Object.entries(manifest)) {
  if (!targetDatabase.getCollectionNames().includes(collectionName)) {
    const createResult = targetDatabase.createCollection(collectionName, {
      writeConcern: { w: "majority" },
    });
    if (createResult.ok !== 1) {
      throw new Error(`Could not create '${collectionName}': ${JSON.stringify(createResult)}`);
    }
    print(`Created collection '${collectionName}'.`);
  }

  const collection = targetDatabase.getCollection(collectionName);
  for (const staleName of supersededIndexes[collectionName] || []) {
    if (collection.getIndexes().some((index) => index.name === staleName)) {
      collection.dropIndex(staleName);
      print(`Dropped superseded index '${collectionName}.${staleName}'.`);
    }
  }

  for (const spec of indexSpecs) {
    const createdName = collection.createIndex(spec.key, spec.options);
    if (createdName !== spec.options.name) {
      throw new Error(
        `Index name mismatch on '${collectionName}': expected '${spec.options.name}', got '${createdName}'.`,
      );
    }
    print(`Ensured index '${collectionName}.${createdName}'.`);
  }
}

print(`MongoDB bootstrap completed for database '${databaseName}'.`);
