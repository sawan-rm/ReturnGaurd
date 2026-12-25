import asyncio
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import Distance, VectorParams, PointStruct
from app.config import settings
from app.qdrant_client import COLLECTION_NAME, embed_documents

# Sample corporate return policy
POLICY_DOCS = [
    "General electronics can be returned within 30 days of purchase if unopened.",
    "Laptops and computers have a strict 14-day return window and require a 15% restocking fee.",
    "Clothing and apparel can be returned within 90 days as long as the tags are still attached.",
    "Sale items and clearance items are final sale and cannot be returned or refunded.",
    "If an item arrives damaged, the customer must report it within 3 days to be eligible for a full refund without restocking fees.",
]


async def seed(recreate: bool = True):
    client = AsyncQdrantClient(url=settings.qdrant_url)
    try:
        exists = await client.collection_exists(COLLECTION_NAME)
        if exists and recreate:
            print("Recreating collection...")
            await client.delete_collection(COLLECTION_NAME)
            exists = False

        print("Generating semantic embeddings...")
        vectors = await asyncio.to_thread(embed_documents, POLICY_DOCS)
        vector_size = len(vectors[0])

        if not exists:
            await client.create_collection(
                collection_name=COLLECTION_NAME,
                vectors_config=VectorParams(size=vector_size, distance=Distance.COSINE),
            )

        points = [
            PointStruct(id=i, vector=vector, payload={"text": text})
            for i, (text, vector) in enumerate(zip(POLICY_DOCS, vectors))
        ]

        print("Uploading to Qdrant...")
        await client.upsert(collection_name=COLLECTION_NAME, points=points)
        print(f"✅ Policy seeded successfully! {len(points)} documents uploaded (dim={vector_size}).")
    finally:
        await client.close()


async def ensure_policy_seeded():
    client = AsyncQdrantClient(url=settings.qdrant_url)
    try:
        exists = await client.collection_exists(COLLECTION_NAME)
        if exists:
            count_res = await client.count(collection_name=COLLECTION_NAME)
            if count_res.count > 0:
                return
    finally:
        await client.close()

    await seed(recreate=False)


if __name__ == "__main__":
    asyncio.run(seed(recreate=True))