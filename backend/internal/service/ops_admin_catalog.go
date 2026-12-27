package service

import (
	"context"
	"database/sql"
	"encoding/json"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode"

	"github.com/Wei-Shaw/sub2api/internal/monitoring"
)

type OpsAdminCatalog struct {
	SchemaVersion string        `json:"schema_version"`
	GeneratedAt   time.Time     `json:"generated_at"`
	Users         []catalogUser `json:"users"`
	APIKeys       []catalogKey  `json:"api_keys"`
}

type catalogUser struct {
	UserID   int64  `json:"user_id"`
	UserRef  string `json:"user_ref"`
	Username string `json:"username"`
	Email    string `json:"email"`
	Active   bool   `json:"active_in_ring"`
}

type catalogKey struct {
	APIKeyID  int64  `json:"api_key_id"`
	KeyRef    string `json:"key_ref"`
	UserID    int64  `json:"user_id"`
	UserRef   string `json:"user_ref"`
	Username  string `json:"username"`
	UserEmail string `json:"user_email"`
	Name      string `json:"name"`
	KeyMasked string `json:"key_masked"`
	Active    bool   `json:"active_in_ring"`
}

var catalogSecret = regexp.MustCompile(`(?i)sk-[a-z0-9_.-]{8,}`)

func catalogText(s string, limit int) string {
	s = strings.Map(func(r rune) rune {
		if unicode.IsControl(r) {
			return -1
		}
		return r
	}, s)
	// User-controlled labels can themselves contain pasted credentials.
	if catalogSecret.MatchString(s) {
		return "…"
	}
	runes := []rune(s)
	return string(runes[:min(limit, len(runes))])
}

type catalogIDs map[int64]bool

func (r *OpsProjectionReader) activeCatalogIDs(ctx context.Context) (catalogIDs, catalogIDs, error) {
	users, keys := catalogIDs{}, catalogIDs{}
	w := r.writer
	if w == nil {
		return users, keys, nil
	}
	if w.store == nil || w.maxItems > maxProjectionRows {
		return nil, nil, errProjectionUnavailable
	}
	rows, err := w.store.List(ctx, w.maxItems)
	if err != nil {
		return nil, nil, errProjectionUnavailable
	}
	for _, raw := range rows {
		if err := ctx.Err(); err != nil {
			return nil, nil, err
		}
		var ids struct {
			User int64 `json:"user_id"`
			Key  int64 `json:"api_key_id"`
		}
		if json.Unmarshal([]byte(raw), &ids) != nil {
			continue
		}
		if ids.User > 0 {
			users[ids.User] = true
		}
		if ids.Key > 0 {
			keys[ids.Key] = true
		}
	}
	return users, keys, nil
}

// Order before applying LIMIT so even a low-ID active entry wins over an
// inactive one. Only positional placeholders and fixed SQL enter the query.
func (ids catalogIDs) query(ctx context.Context, db *sql.DB, query, idColumn, pattern string, limit int) (*sql.Rows, error) {
	args := []any{pattern}
	query += " ORDER BY "
	if len(ids) > 0 {
		var params []string
		for id := range ids {
			args = append(args, id)
			params = append(params, "$"+strconv.Itoa(len(args)))
		}
		query += "(" + idColumn + " IN (" + strings.Join(params, ",") + ")) DESC, "
	}
	args = append(args, limit)
	query += idColumn + " DESC LIMIT $" + strconv.Itoa(len(args))
	return db.QueryContext(ctx, query, args...)
}

const catalogUserMatch = `lower(u.username) LIKE lower($1) ESCAPE '!'
	OR lower(u.email) LIKE lower($1) ESCAPE '!'
	OR CAST(u.id AS text) LIKE $1 ESCAPE '!'`

// The key alphabet is ASCII. Match only the same visible bytes as MaskOpsAPIKey,
// never the hidden portion (even an existence check would leak it).
const catalogKeyMatch = `lower(k.name) LIKE lower($1) ESCAPE '!'
	OR CAST(k.id AS text) LIKE $1 ESCAPE '!'
	OR lower(CASE WHEN length(trim(k.key)) >= 24 THEN substr(trim(k.key),1,8) || '…' || substr(trim(k.key),length(trim(k.key))-3,4)
		WHEN length(trim(k.key)) > 0 THEN '…' ELSE '' END) LIKE lower($1) ESCAPE '!'`

func (r *OpsProjectionReader) AdminCatalog(ctx context.Context, q string, limit int) (*OpsAdminCatalog, error) {
	if r.db == nil || limit < 1 || limit > 200 {
		return nil, errProjectionUnavailable
	}
	out := &OpsAdminCatalog{SchemaVersion: "1.0", GeneratedAt: time.Now().UTC(), Users: []catalogUser{}, APIKeys: []catalogKey{}}
	users, keys, err := r.activeCatalogIDs(ctx)
	if err != nil {
		return nil, err
	}
	pattern := "%" + strings.NewReplacer("!", "!!", "%", "!%", "_", "!_").Replace(q) + "%"
	rows, err := users.query(ctx, r.db, `SELECT u.id,u.username,u.email FROM users u WHERE u.deleted_at IS NULL AND (`+catalogUserMatch+")", "u.id", pattern, limit)
	if err != nil {
		return nil, errProjectionUnavailable
	}
	defer rows.Close()
	for rows.Next() {
		var u catalogUser
		if rows.Scan(&u.UserID, &u.Username, &u.Email) != nil {
			return nil, errProjectionUnavailable
		}
		u.UserRef = "U" + strconv.FormatInt(u.UserID, 10)
		u.Username = catalogText(u.Username, 64)
		u.Email = catalogText(u.Email, 320)
		u.Active = users[u.UserID]
		out.Users = append(out.Users, u)
	}
	if rows.Err() != nil {
		return nil, errProjectionUnavailable
	}
	keyRows, err := keys.query(ctx, r.db, `SELECT k.id,u.id,u.username,u.email,k.name,k.key
		FROM api_keys k JOIN users u ON u.id=k.user_id
		WHERE k.deleted_at IS NULL AND u.deleted_at IS NULL AND (`+catalogUserMatch+" OR "+catalogKeyMatch+")", "k.id", pattern, limit)
	if err != nil {
		return nil, errProjectionUnavailable
	}
	defer keyRows.Close()
	for keyRows.Next() {
		var k catalogKey
		var raw string
		if keyRows.Scan(&k.APIKeyID, &k.UserID, &k.Username, &k.UserEmail, &k.Name, &raw) != nil {
			return nil, errProjectionUnavailable
		}
		k.KeyMasked = monitoring.MaskOpsAPIKey(raw)
		k.KeyRef = "K" + strconv.FormatInt(k.APIKeyID, 10)
		k.UserRef = "U" + strconv.FormatInt(k.UserID, 10)
		k.Username = catalogText(k.Username, 64)
		k.UserEmail = catalogText(k.UserEmail, 320)
		k.Name = catalogText(k.Name, 64)
		k.Active = keys[k.APIKeyID]
		out.APIKeys = append(out.APIKeys, k)
	}
	if keyRows.Err() != nil {
		return nil, errProjectionUnavailable
	}
	return out, nil
}
