package gamepresets

// Action is what the controller asks for: "apply" the preset, or
// "remember" it as the game's association.
type Action struct {
	Kind   string
	Preset string
	Game   Game
}

// Controller decides when to apply a game's preset and when to remember a
// manual one (AutoPresetController).
//
// The preset is never put back when the game closes: it stays until the user
// or the next game changes it. A preset the user picks by hand while the game
// runs is reported once as a "remember" action so it becomes that game's
// association; nothing is applied for it. Only ticks where the game is
// present can remember: a change made after it closed is never attributed to
// it.
type Controller struct {
	resolve     func(Game) *string
	canRemember func(Game) bool

	game     *Game
	expected *string // preset we set, or found, for this game
	reassess bool
}

// NewController builds a controller. canRemember vetoes "remember" for a game
// (an explicit "do not change" must not become an association); nil: always.
func NewController(resolve func(Game) *string, canRemember func(Game) bool) *Controller {
	if canRemember == nil {
		canRemember = func(Game) bool { return true }
	}
	return &Controller{resolve: resolve, canRemember: canRemember}
}

func (c *Controller) clear() { c.game, c.expected, c.reassess = nil, nil, false }

// ActiveGame is the game of the current session (nil when none).
func (c *Controller) ActiveGame() *Game { return c.game }

// Reset forgets everything (the feature was turned off).
func (c *Controller) Reset() { c.clear() }

// Reassess re-resolves the active game's target on the next tick (its
// association changed).
func (c *Controller) Reassess() {
	if c.game != nil {
		c.reassess = true
	}
}

// ApplyFailed: an "apply" did not go through, so the preset still active is
// not a manual choice and must not be remembered for the game.
func (c *Controller) ApplyFailed(preset string) {
	if c.expected != nil && *c.expected == preset {
		c.expected = nil
	}
}

func (c *Controller) evaluate(g Game, current *string) *Action {
	target := c.resolve(g)
	if target != nil && (current == nil || *target != *current) {
		c.expected = target
		return &Action{"apply", *target, g}
	}
	if target != nil {
		c.expected = target
	} else {
		c.expected = current
	}
	return nil
}

// Tick feeds the detected game (nil: none) and the active preset (nil:
// unknown); it returns what to do, nil for nothing.
func (c *Controller) Tick(g *Game, current *string) *Action {
	if g == nil {
		// Session over, at once: whatever the user does while the game is
		// away is not about the game.
		c.clear()
		return nil
	}
	if c.game == nil || g.Key != c.game.Key {
		gg := *g
		c.game = &gg
		c.reassess = false
		return c.evaluate(gg, current)
	}
	gg := *g
	c.game = &gg
	if c.reassess {
		c.reassess = false
		return c.evaluate(gg, current)
	}
	if current != nil && c.expected != nil && *current != *c.expected {
		cur := *current
		c.expected = &cur // the user changed it by hand
		if c.canRemember(gg) {
			return &Action{"remember", cur, gg}
		}
	} else if c.expected == nil {
		c.expected = current
	}
	return nil
}
