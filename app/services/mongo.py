"""Shared Mongo connection, with no index initialization on import."""

from pymongo import MongoClient

from app.services.secret_fields import SecretDatabase
from config import Config

client: MongoClient = MongoClient(
    Config.MONGO_URI,
    maxPoolSize=25,
    minPoolSize=5,
    serverSelectionTimeoutMS=5000,
    connectTimeoutMS=5000,
    socketTimeoutMS=5000,
    retryWrites=True,
    retryReads=True,
)
db = SecretDatabase(client.get_database(Config.MONGO_DB))
