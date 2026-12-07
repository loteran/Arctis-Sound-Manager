package clips

// The folder picker for "Change…" (QFileDialog.getExistingDirectory in the
// Qt page): the FileChooser portal, which is the desktop's own dialog.

import (
	"errors"
	"fmt"
	"net/url"
	"os"
	"time"

	"github.com/godbus/dbus/v5"
)

// ErrCancelled is a picker the user dismissed.
var ErrCancelled = errors.New("cancelled")

var chooserToken int

// PickFolder asks for a directory; "" with ErrCancelled when dismissed.
func PickFolder(title, current string) (string, error) {
	b, err := getBus()
	if err != nil {
		return "", err
	}
	chooserToken++
	token := fmt.Sprintf("asm_fc_%d_%d", os.Getpid(), chooserToken)
	opts := map[string]dbus.Variant{
		"handle_token": dbus.MakeVariant(token),
		"directory":    dbus.MakeVariant(true),
		"modal":        dbus.MakeVariant(true),
	}
	if current != "" {
		opts["current_folder"] = dbus.MakeVariant(append([]byte(current), 0))
	}
	res, err := b.request("org.freedesktop.portal.FileChooser", "OpenFile", token, 30*time.Minute, "", title, opts)
	if err != nil {
		if _, ok := err.(*portalCode); ok {
			return "", ErrCancelled
		}
		return "", err
	}
	v, ok := res["uris"]
	if !ok {
		return "", ErrCancelled
	}
	uris, _ := v.Value().([]string)
	if len(uris) == 0 {
		return "", ErrCancelled
	}
	u, err := url.Parse(uris[0])
	if err != nil || u.Scheme != "file" {
		return "", fmt.Errorf("not a local folder: %s", uris[0])
	}
	return u.Path, nil
}
