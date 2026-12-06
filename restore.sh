#!/bin/bash
#
# MediaWiki restoration script for backups made using backup.sh
#
# Copyright Adrien D 2014 CC-BY-SA
#

################################################################################
## Includes backup.sh to get access to its functions
DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
. "$DIR/backup.sh" || exit $?

################################################################################
## Output command usage
function usage_restore {
    local NAME
    NAME=$(basename -- "$0") || return $?
    cat << EOF
Usage: $NAME -a backup-archive -w installation/dir [-p mysql-password [-d] [-u]]

OPTIONS:
    -h  Show this message.
    -a  The archive containing the backup.
    -w  The wiki installation directory where the backup should be restored.
    -p  The MySQL root password.
    -d  Recreate the wiki MySQL database, based on the DB name found in the backup archive.
    -u  Recreate the wiki MySQL user, based on the user found in the backup archive.
EOF
}

################################################################################
## Get and validate CLI options

function get_options {
    RESTORE_USER=
    RESTORE_DB=

    while getopts 'hdua:w:p:' OPT; do
        case $OPT in
            h) usage_restore; exit 1;;
            d) RESTORE_DB=1;;
            u) RESTORE_USER=1;;
            a) ARCHIVE_FILE=$OPTARG;;
            w) INSTALL_DIR=$OPTARG;;
            p) MYSQL_ROOT_PWD=$OPTARG;;
            *) usage_restore; exit 1;;
        esac
    done

    ## Check WIKI_WEB_DIR
    if [ -z "$INSTALL_DIR" ]; then
        echo "Please specify the wiki directory with -w" 1>&2
        usage_restore; exit 1;
    fi
    if [ ! -d "$INSTALL_DIR" ]; then
        mkdir --parents -- "$INSTALL_DIR";
        if [ ! -d "$INSTALL_DIR" ]; then
            echo "Wiki installation directory does not exist and cannot be created" 1>&2
            exit 1;
        fi
    fi
    
    ## Check BKP_DIR
    if [ -z "$ARCHIVE_FILE" ]; then
        echo "Please provide an archive file -a" 1>&2
        usage_restore; exit 1;
    fi
    if [ ! -f "$ARCHIVE_FILE" ]; then
        echo "Backup archive $ARCHIVE_FILE does not exist" 1>&2
        exit 1;
    fi
}

################################################################################
## MySQL wiki database and user creation

function execute_sql {
    SQL_STATEMENT=$1
    echo "Executing statement : '$SQL_STATEMENT'"
    printf '%s\n' "$SQL_STATEMENT" | mysql -u root --password="$MYSQL_ROOT_PWD" --host="$DB_HOST"
}
  
function restore_database {
    execute_sql "create database $DB_NAME;"
}

#Information taken from here http://www.mediawiki.org/wiki/Manual:Installation/Creating_system_accounts
#Compared to show grants for '$user'@host, which showed that 'WITH GRANT OPTION' was not set by the original installation in version 1.17
# \note the % system is any IP, but does not work for localhost ! see http://stackoverflow.com/questions/10823854/using-for-host-when-creating-a-mysql-user
function restore_user {
    execute_sql "grant all privileges on $DB_NAME.* to $DB_USER@localhost.localdomain identified by '$DB_PASS';" || return $?
    execute_sql "grant all privileges on $DB_NAME.* to $DB_USER@localhost identified by '$DB_PASS';" || return $?
    execute_sql "grant all privileges on $DB_NAME.* to $DB_USER@'%' identified by '$DB_PASS';"
}

################################################################################
## Database restoration
function restore_database_content {
    if [ -z "$DB_NAME" ]; then
        echo "No database was found, cannot restore sql dump." >&2
        return 1
    fi

    echo "Restoring database '$DB_NAME' from file $SQLFILE" 
    gunzip -c "$SQLFILE" | mysql -u root --password="$MYSQL_ROOT_PWD" --host="$DB_HOST" "$DB_NAME"
}

################################################################################
## Filesystem restoration
function restore_filesystem {
    echo "Extracting filesystem from $FS_BACKUP"
    tar -xzf "$FS_BACKUP" -C "$INSTALL_DIR"
}

################################################################################
## Images restoration
function restore_images {
    echo "Extracting images from $IMG_BACKUP"
    tar -xzf "$IMG_BACKUP" -C "$INSTALL_DIR"
}

################################################################################
## Getting the archive date
function retrieve_archive_info {
    if [[ "$ARCHIVE_BASENAME" != *-mediawiki_backup.tar.gz ]]; then
        echo "Expected a combined archive named <prefix>-mediawiki_backup.tar.gz" >&2
        return 1
    fi
    ARCHIVE_DATE=${ARCHIVE_BASENAME%-mediawiki_backup.tar.gz}
    BACKUP_PREFIX=$TMP_DIR/$ARCHIVE_DATE

    echo "Restoring archive $ARCHIVE_BASENAME dated of $ARCHIVE_DATE."    

    # Analyze the filesystem restoration options
    FS_BACKUP=$BACKUP_PREFIX"-filesystem.tar.gz"
    if [ ! -f "$FS_BACKUP" ]; then
        FS_BACKUP=
    fi

    # Analyze the images restoration options
    IMG_BACKUP=$BACKUP_PREFIX"-images.tar.gz"
    if [ ! -f "$IMG_BACKUP" ]; then
        IMG_BACKUP=
    fi

    # Analyze DB restoration options
    local -a SQL_FILES=()
    local FILE
    for FILE in "$BACKUP_PREFIX"-database_*.sql.gz; do
        [ -f "$FILE" ] && SQL_FILES+=("$FILE")
    done
    if [ "${#SQL_FILES[@]}" -ne 1 ]; then
        echo "Expected exactly one database dump for $ARCHIVE_DATE" >&2
        return 1
    fi
    SQLFILE=${SQL_FILES[0]}
    if [ -z "$FS_BACKUP" ] && [ -z "$IMG_BACKUP" ]; then
        echo "No filesystem or images archive was found" >&2
        return 1
    fi
    gzip -t -- "$SQLFILE" || return $?
    if [ -n "$FS_BACKUP" ]; then
        gzip -t -- "$FS_BACKUP" || return $?
        if ! tar -tzf "$FS_BACKUP" |
            grep -Fx -e './LocalSettings.php' -e 'LocalSettings.php' >/dev/null; then
            echo "Filesystem archive is invalid or lacks LocalSettings.php" >&2
            return 1
        fi
    else
        gzip -t -- "$IMG_BACKUP" || return $?
        tar -tzf "$IMG_BACKUP" >/dev/null || return $?
        if [ ! -f "$INSTALL_DIR/LocalSettings.php" ]; then
            echo "Images-only restoration requires an existing LocalSettings.php" >&2
            return 1
        fi
    fi
    _ENDSQL=${SQLFILE##*_}
    ARCHIVE_DB_CHARSET=${_ENDSQL%%.*}
    echo "SQL dump $(basename -- "$SQLFILE") found, with charset $ARCHIVE_DB_CHARSET."
}

################################################################################
## Archive expansion and clean-up
function expand_single_archive {
    ARCHIVE_BASENAME=$(basename -- "$ARCHIVE_FILE")
    TMP_DIR=$(mktemp -d "${TMPDIR:-/tmp}/mediawiki-restore.XXXXXXXX") || return $?
    tar -xzf "$ARCHIVE_FILE" -C "$TMP_DIR"
}

function cleanup_archive_expansion {
    local STATUS=$?
    trap - EXIT
    if [ -n "$TMP_DIR" ]; then
        run_step "Removing temporary restore files" rm -r -- "$TMP_DIR" || STATUS=1
    fi
    if [ "$STATUS" -ne 0 ]; then
        echo "Restore did not complete successfully; check the wiki and any partial changes before retrying." >&2
    fi
    exit "$STATUS"
}

################################################################################
################################################################################
if [[ "${BASH_SOURCE[0]}" == "$0" ]];then

set -o pipefail
get_options "$@"
TMP_DIR=
trap cleanup_archive_expansion EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
## First restores the filesystem archive
## This will allow us to access LocalSettings.php
run_step "Expanding backup archive" expand_single_archive || exit $?
run_step "Validating backup contents" retrieve_archive_info || exit $?

if [ -n "$FS_BACKUP" ]; then
    run_step "Restoring filesystem" restore_filesystem || exit $?
else
    echo "No filesystem archive was found."
    if [ -n "$IMG_BACKUP" ]; then
        run_step "Restoring images" restore_images || exit $?
    else
        echo "No image archive was found."
    fi
fi

## It is now possible to try reading LocalSettings.php
run_step "Reading wiki settings" get_localsettings_vars || exit $?

if [ -n "$RESTORE_DB" ];then
    run_step "Creating database" restore_database || exit $?
fi
if [ -n "$RESTORE_USER" ];then
    run_step "Creating database user" restore_user || exit $?
fi

run_step "Importing database" restore_database_content || exit $?

# The backup procedure would save LocalSettings in read-only mode
run_step "Restoring write mode" toggle_read_only OFF || exit $?

fi # end sourcing guard
