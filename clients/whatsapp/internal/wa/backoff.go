package wa

import "time"

// The waits before each new attempt. The last one repeats.
var waits = [...]time.Duration{
	time.Second, 2 * time.Second, 5 * time.Second, 15 * time.Second,
	30 * time.Second, time.Minute, 5 * time.Minute,
}

// backoff counts the waits since the last stable connection.
type backoff int

// next is the next wait, with up to a fifth more so that connectors which lost
// their connections together do not return together. random is from 0 to 1.
func (b *backoff) next(random float64) time.Duration {
	wait := waits[min(int(*b), len(waits)-1)]
	*b++
	return wait + time.Duration(random*float64(wait)/5)
}
