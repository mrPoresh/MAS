const fs = require("fs");

const databaseName = process.env.MAS_MONGO_DATABASE || "intent_platform";
const manifestPath = process.env.MAS_MONGO_INDEX_MANIFEST
  || "/opt/mas-mongo/index-manifest.json";

if (!/^[A-Za-z0-9_-]+$/.test(databaseName)) {
  throw new Error(`Unsafe MAS_MONGO_DATABASE value '${databaseName}'.`);
}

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
