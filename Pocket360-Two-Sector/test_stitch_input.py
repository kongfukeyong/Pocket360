import unittest
from sector_stitch_input import delta, basis, overlap, graph

class Circular(unittest.TestCase):
    def test_wrap(self):
        self.assertEqual(delta(179,-179),2)
        self.assertAlmostEqual(overlap((179,0,0),(-179,0,0)),overlap((0,0,0),(2,0,0)))
    def test_circular_connectivity(self):
        p=[(150,0,0),(179,0,0),(-150,0,0),(-120,0,0)]
        g=graph(p)
        self.assertEqual(g["groups"],[[0,1,2,3]])
        self.assertTrue(any(x["a"]==1 and x["b"]==2 for x in g["edges"]))
    def test_full_ring(self):
        p=[(a,0,0) for a in range(-170,181,30)]
        g=graph(p)
        self.assertEqual(len(g["groups"]),1)
        self.assertTrue(any(e["a"]==0 and e["b"]==len(p)-1 for e in g["edges"]))
    def test_disconnected(self):
        self.assertEqual(graph([(0,0,0),(180,0,0)])["groups"],[[0],[1]])
    def test_pole_axes(self):
        f1,*_=basis(0,90,0);f2,*_=basis(180,90,0)
        for a,b in zip(f1,f2):self.assertAlmostEqual(a,b)
        self.assertGreater(overlap((0,90,0),(180,68,0)),.1)
    def test_graph_not_pixel_evidence(self):
        self.assertIn("NOT proof",graph([(0,0,0),(2,0,0)])["note"])
if __name__=="__main__": unittest.main()

