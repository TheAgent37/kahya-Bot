# Discord Bot

A customizable Discord bot that allows server administrators to create dynamic commands and message triggers.

## Overview

This is a Python-based Discord bot built with `discord.py` that enables administrators to create custom commands and automated responses (triggers) in their servers. The bot supports a variety of action types, scope restrictions, and can be easily extended for new functionality.

## Features

- **Custom Commands**: Create commands with various actions (reply, embed, DM, react, random, role)
- **Auto Triggers**: Set up automatic responses based on message content matching patterns
- **Scope Restrictions**: Fine-grained control over who can use commands/triggers and where:
  - Restrict to specific roles
  - Restrict to specific channels
  - Restrict to entire server
- **Admin Dashboard**: Full management interface for commands and triggers
- **Logging**: Comprehensive logging of bot activities and errors

## Installation & Setup

### Prerequisites

- Python 3.13
- PostgreSQL database
- Discord bot token
- Docker (optional but recommended for deployment)

### Configuration

Create a `.env` file with the following variables:

```env
DISCORD_TOKEN=your-bot-token

# Existing PostgreSQL container
DB_NETWORK=your_postgres_network   # docker network the Postgres container is attached to
DB_HOST=your_postgres_container    # container name (or network alias) of the Postgres server
DB_PORT=5432
POSTGRES_USER=botuser
POSTGRES_PASSWORD=change-me
POSTGRES_DB=botdb

# Optional: HTTP(S) proxy for Discord traffic
DISCORD_PROXY=

# Max simultaneous DB connections
DB_POOL_MAX=2

# Command prefix
BOT_PREFIX=!

# Optional: comma-separated Discord user IDs treated as bot owners
OWNER_IDS=
```

### Deployment

The bot can be deployed using Docker with the provided `Dockerfile` and `docker-compose.yml`.

## Core Components

### Cogs (Extensions)

1. **Admin**: Manages bot administrators who can create commands/triggers
2. **Dynamic Commands**: Allows creating, managing, and executing custom user-defined commands  
3. **Triggers**: Implements auto-responses that trigger on message content

### Actions

The bot supports multiple action types for commands and triggers:

- `reply`: Send a plain text message
- `embed`: Send an embed with optional title  
- `dm`: Send message to user via DM
- `react`: Add reactions to the triggering message
- `random`: Choose one random option from a list
- `role`: Toggle a role on the user

### Scope System

Commands and triggers can be restricted using flags:

```
--role @Role      # Require specific role(s)
--channel #chan   # Restrict to specific channel(s)  
--server          # Limit to server where command was created
```

### Database Schema

The bot uses PostgreSQL with four main tables:

1. `dynamic_commands`: Stores custom commands with action types and restrictions
2. `dynamic_triggers`: Stores auto-responses based on message content matching
3. `bot_logs`: Logs bot activities and errors
4. `bot_admins`: Lists bot administrators

## Usage Examples

### Creating a Custom Command

```
!command add welcome reply Welcome to our server, {user}!
```

### Creating an Auto Trigger

```
!trigger add contains "hello" reply Hi there, {user}!
```

### Restricting Access

```
!command add welcome reply Welcome to our server, {user}! --role @Members
```

## Contributing

Feel free to submit issues or pull requests for improvements or new features.
